"""Raw longitudinal e1RM observations and descriptive trend points.

One point per session, exact exercise identity, no interpolation. The series applies no age
decay and no calibration; those belong only to the prescription load base.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, cast

import pandas as pd

from strength_coach.features import strength_observations
from strength_coach.store import queries
from strength_coach.utils import exercises


@dataclass(frozen=True)
class RawObservation:
    """One source observation used to estimate a strength trend."""

    exercise_id: str
    session_id: str
    date: str
    estimate: strength_observations.RawEstimate
    load_basis: str | None = None
    raw_exercise: str | None = None


@dataclass(frozen=True)
class TrendPoint:
    """Smoothed strength estimate at a point in the requested date range."""

    date: str
    kg: float
    rolling_median_kg: float
    n_window: int


@dataclass(frozen=True)
class Break:
    """A detected break separating adjacent blocks of training observations."""

    date: str
    reason: str


def _excluded_sets(conn) -> dict[int, str]:
    return {
        int(row["set_id"]): str(row["kind"])
        for row in conn.execute(
            "SELECT set_id, kind FROM high_intensity_exposure WHERE set_id IS NOT NULL"
        )
    }


def _session_ids(
    conn,
    from_date: str,
    to_date: str,
    session_type: str | None,
    include_deloads: bool,
) -> set[str] | None:
    sessions = queries.sessions(conn, start=from_date, end=to_date)
    if sessions.empty:
        return set()
    allowed: set[str] = set()
    for _, row in sessions.iterrows():
        if session_type and str(row.get("session_type")) != session_type:
            continue
        flags = row.get("flags")
        if not include_deloads:
            try:
                parsed = json.loads(flags) if isinstance(flags, str) else (flags or [])
            except (TypeError, ValueError):
                parsed = str(flags or "").split(";")
            if "deload" in {str(item) for item in parsed}:
                continue
        allowed.add(str(row["session_id"]))
    return allowed


def _best_with_quality(
    group: pd.DataFrame,
    session_id: str,
    exercise_id: str,
    props: dict[str, Any],
    excluded: dict[int, str],
    quality: str,
) -> strength_observations.RawEstimate | None:
    best = None
    for row in group.to_dict("records"):
        result = strength_observations.raw_set_e1rm(
            cast(Any, row), props, excluded_set_kinds=excluded
        )
        if isinstance(result, strength_observations.Unavailable):
            continue
        if result.quality != quality:
            continue
        if best is None or (result.kg, result.set_id or -1) > (best.kg, best.set_id or -1):
            best = result
    return best


def _derived_observations(
    conn,
    exercise_id: str,
    from_date: str,
    to_date: str,
    *,
    quality: str,
    session_type: str | None,
    include_deloads: bool,
    session_ids: set[str] | None = None,
) -> list[RawObservation]:
    from strength_coach.analytics import core as derived_core

    rows = derived_core.strength_sets(conn, exercise_id, from_date, to_date)
    if not rows:
        return []
    # The caller may have read the sessions once for a whole batch; reading them per exercise
    # was most of the reference bundle's build time.
    allowed = (
        _session_ids(conn, from_date, to_date, session_type, include_deloads)
        if session_ids is None else session_ids
    )
    if allowed is not None:
        rows = [row for row in rows if str(row["session_id"]) in allowed]
    best: dict[str, tuple[strength_observations.RawEstimate, dict]] = {}
    for row in rows:
        payload = json.loads(row["strength_json"])
        data = dict(payload["estimate"])
        if data.get("quality") != quality:
            continue
        data["flags"] = tuple(data.get("flags") or ())
        estimate = strength_observations.RawEstimate(**data)
        current = best.get(str(row["session_id"]))
        if current is None or (estimate.kg, estimate.set_id or -1) > (
            current[0].kg, current[0].set_id or -1
        ):
            best[str(row["session_id"])] = (estimate, payload)
    out = [
        RawObservation(
            exercise_id=exercise_id,
            session_id=session_id,
            date=estimate.occurred_on,
            estimate=estimate,
            load_basis=payload.get("load_basis"),
            raw_exercise=payload.get("raw_exercise"),
        )
        for session_id, (estimate, payload) in best.items()
    ]
    by_day: dict[str, RawObservation] = {}
    for observation in out:
        current = by_day.get(observation.date)
        if current is None or (
            observation.estimate.kg, observation.estimate.set_id or -1
        ) > (
            current.estimate.kg, current.estimate.set_id or -1
        ):
            by_day[observation.date] = observation
    return sorted(by_day.values(), key=lambda item: (item.date, item.session_id))


def _observations(
    conn,
    exercise_id: str,
    from_date: str,
    to_date: str,
    *,
    quality: str,
    session_type: str | None,
    include_deloads: bool,
    frame=None,
    session_ids: set[str] | None = None,
    excluded: dict[int, str] | None = None,
) -> list[RawObservation]:
    if frame is None:
        from strength_coach.analytics import core as derived_core

        if derived_core.ensure(conn):
            return _derived_observations(
                conn, exercise_id, from_date, to_date,
                quality=quality, session_type=session_type,
                include_deloads=include_deloads, session_ids=session_ids,
            )
        frame = queries.clean_sets(conn, start=from_date, end=to_date)
    if frame.empty:
        return []
    frame = frame[frame["exercise_id"].astype(str).eq(str(exercise_id))]
    if frame.empty:
        return []
    allowed = (
        _session_ids(conn, from_date, to_date, session_type, include_deloads)
        if session_ids is None else session_ids
    )
    if allowed is not None:
        frame = frame[frame["session_id"].astype(str).isin(allowed)]
    if frame.empty:
        return []
    entities = exercises.taxonomy().entities
    props = dict(entities.get(str(exercise_id), {}))
    if excluded is None:
        excluded = _excluded_sets(conn)
    out: list[RawObservation] = []
    for session_id, group in frame.groupby("session_id", sort=True):
        best = _best_with_quality(group, str(session_id), exercise_id, props, excluded, quality)
        if best is None:
            continue
        row = group[group["set_id"].astype(int).eq(int(cast(Any, best.set_id)))].head(1)
        load_basis = None if row.empty else str(row.iloc[0].get("load_basis") or "")
        raw_exercise = None if row.empty else str(row.iloc[0].get("raw_exercise") or "")
        out.append(RawObservation(
            exercise_id=exercise_id,
            session_id=str(session_id),
            date=best.occurred_on,
            estimate=best,
            load_basis=load_basis or None,
            raw_exercise=raw_exercise or None,
        ))
    # One point per training day: choose the best eligible fragment, never average them.
    by_day: dict[str, RawObservation] = {}
    for observation in out:
        current = by_day.get(observation.date)
        if current is None or (
            observation.estimate.kg, observation.estimate.set_id or -1
        ) > (
            current.estimate.kg, current.estimate.set_id or -1
        ):
            by_day[observation.date] = observation
    return sorted(by_day.values(), key=lambda item: (item.date, item.session_id))


def observations(
    conn,
    exercise_id: str,
    from_date: str,
    to_date: str,
    *,
    session_type: str | None = None,
    include_deloads: bool = True,
    frame=None,
    session_ids: set[str] | None = None,
    excluded: dict[int, str] | None = None,
) -> list[RawObservation]:
    """Eligible ok session bests for one exact exercise in the date range."""
    return _observations(
        conn, exercise_id, from_date, to_date,
        quality=strength_observations.QUALITY_OK,
        session_type=session_type,
        include_deloads=include_deloads,
        frame=frame,
        session_ids=session_ids,
        excluded=excluded,
    )


def degraded_observations(
    conn,
    exercise_id: str,
    from_date: str,
    to_date: str,
    *,
    session_type: str | None = None,
    include_deloads: bool = True,
    session_ids: set[str] | None = None,
) -> list[RawObservation]:
    """Degraded session bests, kept out of the primary line and median."""
    return _observations(
        conn, exercise_id, from_date, to_date,
        quality=strength_observations.QUALITY_DEGRADED,
        session_type=session_type,
        include_deloads=include_deloads,
        session_ids=session_ids,
    )


def allowed_session_ids(
    conn,
    from_date: str,
    to_date: str,
    *,
    session_type: str | None = None,
    include_deloads: bool = True,
) -> set[str]:
    """The sessions an e1RM series may use, read once for a whole batch of exercises.

    Reading the session frame per exercise is what made the offline reference bundle slow; a
    caller that builds many series passes this set to every call.
    """
    allowed = _session_ids(conn, from_date, to_date, session_type, include_deloads)
    return allowed if allowed is not None else set()


def rolling_median(
    points: list[RawObservation],
    n: int = 3,
) -> list[TrendPoint]:
    if not points:
        return []
    out: list[TrendPoint] = []
    for index, point in enumerate(points):
        window = points[max(0, index - n + 1):index + 1]
        values = sorted(item.estimate.kg for item in window)
        middle = len(values) // 2
        median = (
            values[middle]
            if len(values) % 2
            else (values[middle - 1] + values[middle]) / 2.0
        )
        out.append(TrendPoint(point.date, point.estimate.kg, float(median), len(window)))
    return out


def series_breaks(points: list[RawObservation], taxonomy: Any = None) -> list[Break]:
    """Explicit identity/load-basis markers; equipment is not stored and is not inferred."""
    if not points:
        return []
    breaks: list[Break] = []
    for previous, current in zip(points, points[1:], strict=False):
        reasons = []
        if previous.raw_exercise and current.raw_exercise and previous.raw_exercise != current.raw_exercise:
            reasons.append("raw exercise identity changed")
        if previous.load_basis and current.load_basis and previous.load_basis != current.load_basis:
            reasons.append("load basis changed")
        if reasons:
            breaks.append(Break(current.date, "; ".join(reasons)))
    return breaks


def summarize(points: list[RawObservation]) -> dict[str, Any]:
    if not points:
        return {"n": 0, "status": "unavailable", "latest": None, "best": None,
                "recent_median_kg": None}
    values = [point.estimate.kg for point in points]
    recent = values[-3:]
    recent_median = sorted(recent)[len(recent) // 2] if len(recent) % 2 else (
        (sorted(recent)[len(recent) // 2 - 1] + sorted(recent)[len(recent) // 2]) / 2.0
    )
    status = "points_only" if len(points) < 3 else (
        "limited" if len(points) < 5 else "descriptive"
    )
    best = max(points, key=lambda point: (point.estimate.kg, point.date))
    return {
        "n": len(points),
        "status": status,
        "latest": {"date": points[-1].date, "kg": round(values[-1], 1)},
        "best": {"date": best.date, "kg": round(best.estimate.kg, 1)},
        "recent_median_kg": round(recent_median, 1),
        "change_from_median_kg": round(values[-1] - recent_median, 1),
        "trend_statement": None if len(points) < 5 else "descriptive rolling median available",
    }

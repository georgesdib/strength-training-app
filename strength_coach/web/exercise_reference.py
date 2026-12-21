"""Exercise reference data: the payloads behind the single-exercise routes.

These are module functions rather than handler methods so the reference bundle can build them
in a background thread without an HTTP request. The routes delegate here, so there is exactly one
implementation of each payload — the bundle and the single-exercise reads cannot drift.
"""

from __future__ import annotations

import datetime

from strength_coach.features import derived as derived_feature
from strength_coach.features import exercise_history as exercise_history_feature
from strength_coach.features import strength_trend as strength_trend_feature
from strength_coach.store import exercise_admin, exercise_notes
from strength_coach.utils import exercises


def performance_e1rm(conn, query: dict, *, session_ids: set[str] | None = None) -> dict:
    """The e1RM series for one exercise under the generic route's query parameters."""
    exercise_id = query.get("exercise_id", [None])[0]
    if not exercise_id:
        raise ValueError("exercise_id is required")
    to_date = query.get("to", [datetime.date.today().isoformat()])[0]
    from_date = query.get("from", ["1900-01-01"])[0]
    session_type = query.get("session_type", [None])[0] or None
    include_deloads = str(query.get("include_deloads", ["false"])[0]).lower() in {
        "1", "true", "yes", "on"
    }
    min_quality = str(query.get("quality", ["ok"])[0]).lower()
    if min_quality not in {"ok", "degraded"}:
        raise ValueError("quality must be ok or degraded")
    points = strength_trend_feature.observations(
        conn, exercise_id, from_date, to_date,
        session_type=session_type, include_deloads=include_deloads,
        session_ids=session_ids,
    )
    trend = strength_trend_feature.rolling_median(points)
    degraded = (
        strength_trend_feature.degraded_observations(
            conn, exercise_id, from_date, to_date,
            session_type=session_type, include_deloads=include_deloads,
            session_ids=session_ids,
        )
        if min_quality == "degraded" else []
    )
    return {
        "exercise_id": exercise_id,
        "from": from_date,
        "to": to_date,
        "filters": {
            "session_type": session_type,
            "include_deloads": include_deloads,
            "quality": min_quality,
        },
        "basis": "raw_formula_epley_rir",
        "decay": "not_applied",
        "calibration": "not_applied",
        "points": [
            {
                "date": point.date,
                "kg": round(point.kg, 1),
                "rolling_median_kg": round(point.rolling_median_kg, 1),
                "n_window": point.n_window,
            }
            for point in trend
        ],
        "degraded": [
            {
                "date": point.date,
                "kg": round(point.estimate.kg, 1),
                "quality": point.estimate.quality,
                "reason": "degraded observation; excluded from primary line and median",
            }
            for point in degraded
        ],
        "breaks": [
            {"date": item.date, "reason": item.reason}
            for item in strength_trend_feature.series_breaks(points)
        ],
        "break_detection": {
            "raw_exercise_alias": True,
            "load_basis": True,
            "equipment": False,
            "limitation": "equipment changes are not stored and cannot be detected",
        },
        "summary": strength_trend_feature.summarize(points),
    }


def detail(
    conn,
    exercise_id: str,
    *,
    today: datetime.date | None = None,
    entities: list[dict] | None = None,
    session_ids: set[str] | None = None,
) -> dict | None:
    """Read-only exercise configuration and the existing e1RM series.

    The reference bundle passes the catalogue it already read: building 144 entries used to
    re-read and re-parse the same YAML 144 times, which was most of the bundle's build time.
    """
    rows = entities if entities is not None else exercise_admin.catalog()["entities"]
    row = next((item for item in rows if item["id"] == exercise_id), None)
    if row is None:
        return None
    properties = dict(row.get("props") or {})
    applicable = derived_feature.e1rm_applicable(properties)
    e1rm = None
    if applicable:
        to_date = (today or datetime.date.today()).isoformat()
        from_date = (
            datetime.date.fromisoformat(to_date) - datetime.timedelta(days=365)
        ).isoformat()
        e1rm = performance_e1rm(conn, {
            "exercise_id": [exercise_id],
            "from": [from_date],
            "to": [to_date],
            "quality": ["degraded"],
        }, session_ids=session_ids)
    return {
        "exercise": {
            "id": row["id"],
            "display": row["display"],
            "pattern": row.get("pattern"),
            "source": row.get("source"),
        },
        # The athlete's setup note travels with the detail and the reference bundle so the
        # phone can show it offline. It is not exercise taxonomy, so it is not in properties.
        "note": exercise_notes.get(conn, exercise_id),
        "properties": properties,
        "e1rm_applicable": applicable,
        "e1rm": e1rm,
        "e1rm_reason": None if applicable else "not marked e1RM-applicable",
    }


def history(conn, exercise_id: str, *, limit: int, offset: int) -> dict | None:
    if exercise_id not in exercises.taxonomy().entities:
        return None
    return exercise_history_feature.history(
        conn, exercise_id, limit=max(1, min(100, limit)),
        offset=max(0, offset), include_analytics=False,
    )


def entry(
    conn, exercise_id: str, *, history_limit: int = 5, entities: list[dict] | None = None,
    session_ids: set[str] | None = None,
) -> dict | None:
    """One bundle entry: the same detail and history the single routes return."""
    loaded = detail(conn, exercise_id, entities=entities, session_ids=session_ids)
    if loaded is None:
        return None
    return {
        "detail": loaded,
        "history": history(conn, exercise_id, limit=history_limit, offset=0),
    }

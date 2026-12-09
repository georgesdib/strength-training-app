"""Descriptive attendance and exposure metrics.

Target-based, not planned adherence: the rolling programme does not persist a calendar. No
metric here can change a prescription.
"""

from __future__ import annotations

import datetime as dt
import statistics
from collections import Counter

from strength_coach.features import training_day
from strength_coach.store import queries

FAMILIES = ("squat", "hinge", "bench")
BENCH_TYPES = {"bench_squat", "bench_hinge"}


def _family(session_type: str) -> str | None:
    if session_type in BENCH_TYPES:
        return "bench"
    if session_type in {"squat", "hinge"}:
        return session_type
    return None


def summary(conn, *, start: dt.date, end: dt.date, weeks: int,
            target_per_week: int | None = None, as_of: str | None = None,
            include_session_ids: bool = False) -> dict:
    days = training_day.group(
        conn, start=start.isoformat(), end=end.isoformat(), with_exercises=False
    )
    completed = len(days)
    if target_per_week is None:
        profile = queries.athlete_profile(conn, as_of=as_of or end.isoformat()) or {}
        target_per_week = profile.get("sessions_per_week_target")
    target = int(target_per_week) * weeks if target_per_week is not None else None
    types = Counter(str(day["session_type"]) for day in days)
    families = Counter(_family(str(day["session_type"])) for day in days)
    families.pop(None, None)

    duration_rows = []
    measured_rows = []
    for day in days:
        if day.get("duration_min") is None:
            continue
        duration_rows.append(float(day["duration_min"]))
        if day.get("duration_basis") == "measured":
            measured_rows.append(float(day["duration_min"]))

    symptoms = queries.symptom_entries(conn, since=start.isoformat())
    symptoms = [row for row in symptoms if str(row["logged_on"])[:10] <= end.isoformat()]
    # `symptom_entries` returns (logged_on, log_id) order, so the last row for a region is its
    # latest state. A level is a state, not a dated episode: it persists until a newer entry for
    # the same region changes it. A day is flared when *any* region's latest level is 2 or more;
    # one region resolving does not clear another region's active state.
    entries = [
        (str(row["logged_on"])[:10], str(row["region"]), int(row["level"]))
        for row in symptoms
    ]
    logged_week_labels = {
        dt.date.fromisoformat(day).strftime("%G-W%V") for day, _region, _level in entries
    }
    # `injury_free_weeks` counts complete Monday-Sunday calendar weeks fully inside the range.
    # A partial week at either end is not a week, and a range with no entry before a week ends
    # leaves that week unknown rather than counting it free.
    injury_free = None
    if entries:
        free_weeks = 0
        # Seed from the state carried into the window: a region that flared before `start`
        # keeps that level until a newer entry changes it, and no row inside the window may
        # exist for it.
        latest_by_region = queries.symptom_levels_before(conn, before=start.isoformat())
        index = 0
        week_start = start + dt.timedelta(days=(7 - start.weekday()) % 7)
        while week_start + dt.timedelta(days=6) <= end:
            week_end = week_start + dt.timedelta(days=6)
            while index < len(entries) and entries[index][0] <= week_end.isoformat():
                _day, region, level = entries[index]
                latest_by_region[region] = level
                index += 1
            if latest_by_region and all(
                level < 2 for level in latest_by_region.values()
            ):
                free_weeks += 1
            week_start = week_end + dt.timedelta(days=1)
        injury_free = free_weeks

    result = {
        "weeks": weeks,
        "from": start.isoformat(),
        "to": end.isoformat(),
        "completed": completed,
        "target": target,
        "pct": round(100 * completed / target, 1) if target else None,
        "target_shortfall": max(0, target - completed) if target is not None else None,
        "completed_vs_planned": None,
        "completed_vs_planned_note": "no stored planned-session calendar",
        "families": {name: int(families.get(name, 0)) for name in FAMILIES},
        "session_types": dict(types),
        "duration": {
            "n": len(duration_rows),
            "mean_min": round(statistics.mean(duration_rows), 1) if duration_rows else None,
            "measured_n": len(measured_rows),
            "measured_mean_min": (
                round(statistics.mean(measured_rows), 1) if measured_rows else None
            ),
        },
        "symptom_weeks_logged": len(logged_week_labels),
        "injury_free_weeks": injury_free,
        "note": "target-based attendance, not a stored plan; no prescription effect",
    }
    if include_session_ids:
        result["session_ids"] = sorted({
            str(fragment["session_id"])
            for day in days
            for fragment in (day.get("fragments") or ())
            if fragment.get("session_id")
        })
    return result

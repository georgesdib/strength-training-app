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
    symptoms = [row for row in symptoms if str(row["logged_on"]) <= end.isoformat()]
    by_day: dict[str, int] = {}
    for row in symptoms:
        day = str(row["logged_on"])[:10]
        by_day[day] = max(by_day.get(day, 0), int(row["level"]))
    logged_week_labels = {
        dt.date.fromisoformat(day).strftime("%G-W%V") for day in by_day
    }
    # A symptom log is a state, not a dated episode with an automatic end: the latest entry
    # persists until another entry changes it. Weeks before the first entry stay unknown.
    injury_free = None
    if by_day:
        state: bool | None = None
        free_weeks = 0
        cursor = start
        while cursor <= end:
            week_start = cursor - dt.timedelta(days=cursor.weekday())
            week_end = min(week_start + dt.timedelta(days=6), end)
            for day in sorted(d for d in by_day if week_start <= dt.date.fromisoformat(d) <= week_end):
                state = by_day[day] < 2
                by_day.pop(day, None)
            if state is True:
                free_weeks += 1
            cursor = week_end + dt.timedelta(days=1)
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

"""Read-only AFC-5a rolling gate status.

The AFC-5a pre-registration starts with a count-only H0 yield gate over a rolling 12-week
window: at least 20 comparable sessions with a main-lift working set and at least 8 sessions
containing one main lift. This module reports only those counts, the window and exclusions.
It never reads e1RM, RIR medians, trends or stagnation, and it never writes.
"""

from __future__ import annotations

import datetime as dt
from collections import defaultdict
from typing import Any

from strength_coach.features import observations
from strength_coach.store import queries
from strength_coach.utils import exercises

WINDOW_DAYS = 84  # 12 weeks; the pre-registered fixed length
REQUIRED_SESSIONS = 20
REQUIRED_LIFT_SESSIONS = 8


def status(conn, *, on_date: str) -> dict[str, Any]:
    """Return the rolling 12-week H0 yield-gate status as of ``on_date``.

    The window is the 84 days ending on ``on_date`` inclusive. A comparable session counts
    toward the gate when it contains at least one clean working set for a main lift. The
    best main lift is the one present in the most comparable sessions. Only counts and
    identities are returned; no outcome metric is read.
    """
    day = dt.date.fromisoformat(str(on_date))
    start = (day - dt.timedelta(days=WINDOW_DAYS)).isoformat()
    end = day.isoformat()
    sessions, excluded = observations.comparable_sessions(conn, start, end)
    taxonomy = exercises.taxonomy()
    main_lifts = {
        str(exercise_id): entity
        for exercise_id, entity in taxonomy.entities.items()
        if entity.get("main_lift")
    }
    per_lift: dict[str, set[str]] = defaultdict(set)
    eligible = 0
    for session in sessions:
        workout_id = str(session["workout_id"])
        lifts = {
            str(row["exercise_id"])
            for row in queries.session_clean_sets(conn, workout_id)
            if row.get("is_working_set")
            and str(row.get("exercise_id")) in main_lifts
        }
        if lifts:
            eligible += 1
        for lift in lifts:
            per_lift[lift].add(workout_id)
    best_lift = None
    if per_lift:
        lift_id, ids = sorted(
            per_lift.items(), key=lambda item: (-len(item[1]), item[0])
        )[0]
        entity = main_lifts.get(lift_id) or {}
        best_lift = {
            "exercise_id": lift_id,
            "display": str(entity.get("display") or lift_id),
            "sessions": len(ids),
        }
    gate_excluded = dict(excluded)
    gate_excluded["no_main_lift"] = len(sessions) - eligible
    met = eligible >= REQUIRED_SESSIONS and bool(
        best_lift and best_lift["sessions"] >= REQUIRED_LIFT_SESSIONS
    )
    return {
        "as_of": end,
        "window_start": start,
        "window_end": end,
        "met": met,
        "eligible_sessions": eligible,
        "required_sessions": REQUIRED_SESSIONS,
        "base_comparable_sessions": len(sessions),
        "without_main_lift": len(sessions) - eligible,
        "required_lift_sessions": REQUIRED_LIFT_SESSIONS,
        "best_lift": best_lift,
        "excluded": gate_excluded,
    }

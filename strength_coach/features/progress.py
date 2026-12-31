"""Small descriptive progress dashboard.

This is monitoring, not inference: it reports coverage, a lagged performance ratio, weekly
hard-set volume, the latest back symptom and the current non-zero symptom reading per region.
Nothing here changes a prescription.
"""

from __future__ import annotations

import datetime as dt
import statistics
from collections import defaultdict

from strength_coach.domain import e1rm as e1rm_mod
from strength_coach.domain import symptom_vocabulary
from strength_coach.features import attendance as attendance_feature
from strength_coach.features import volume as volume_feature
from strength_coach.prescribe import schedule as schedule_mod
from strength_coach.prescribe import rust_volume
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.store import queries

SYMPTOM_LIST_LIMIT = 10


def _recent_symptoms(conn) -> list[dict]:
    """The current non-zero symptom reading per region, newest first, with display labels.

    A region is listed only while its latest reading is above "none". Level 0 records that
    the athlete cleared the symptom, so it retires the region instead of joining the list:
    this is a current picture, not a history, and it agrees with the readiness, back and
    deload rules, which already read the latest reading for a region. Severity labels are
    the configured display bands over the same 0-3 scale, never a threshold.
    """
    # symptom_entries returns ascending (logged_on, log_id), so the last row seen for a
    # region is its latest reading; two readings on one day are decided by append order.
    latest: dict[str, dict] = {}
    for row in queries.symptom_entries(conn):
        latest[str(row["region"])] = row
    current = sorted(
        (row for row in latest.values() if int(row.get("level") or 0) >= 1),
        key=lambda row: (str(row["logged_on"]), int(row["log_id"])),
        reverse=True,
    )[:SYMPTOM_LIST_LIMIT]
    bands = {
        band.level: band.label
        for band in symptom_vocabulary.SymptomVocabulary.load().severity_bands
    }
    return [
        {
            "log_id": int(row["log_id"]),
            "date": row["logged_on"],
            "region": row["region"],
            "region_label": str(row["region"]).replace("_", " ").title(),
            "level": int(row["level"]),
            "severity": bands.get(int(row["level"]), str(row["level"])),
            "timing": row["timing"],
        }
        for row in current
    ]


def _session_lift_e1rms(conn) -> tuple[dict[str, dict[str, float]], dict[str, str]]:
    from strength_coach.analytics import core as derived_core

    if derived_core.ensure(conn):
        return derived_core.session_lift_e1rms(conn)
    cursor = conn.execute(
        """
        SELECT session_id, occurred_on, exercise_id, load_kg, reps, rir
          FROM clean_set
         WHERE is_working_set = 1 AND load_kg IS NOT NULL AND load_kg > 0
           AND reps BETWEEN 1 AND 20
           AND voided = 0 AND NOT EXISTS (SELECT 1 FROM session sess WHERE sess.session_id = clean_set.session_id AND sess.voided = 1) AND NOT EXISTS (SELECT 1 FROM clean_set child WHERE child.supersedes_id = clean_set.set_id)
        """
    )
    columns = [description[0] for description in cursor.description]
    rows = [dict(zip(columns, row, strict=False)) for row in cursor.fetchall()]
    best: dict[str, dict[str, float]] = defaultdict(dict)
    dates: dict[str, str] = {}
    for row in rows:
        estimate = e1rm_mod.estimate_e1rm(
            float(row["load_kg"]), int(row["reps"]),
            int(row["rir"]) if row["rir"] is not None else None,
        )
        if estimate is None or not estimate.is_usable:
            continue
        sid = str(row["session_id"])
        exercise = str(row["exercise_id"])
        best[sid][exercise] = max(best[sid].get(exercise, 0.0), estimate.value_kg)
        dates[sid] = str(row["occurred_on"])
    return best, dates


def performance_points(conn, on_date: str, *, lookback_days: int = 56) -> list[dict]:
    """Median session e1RM ratio versus the prior 84-day best for the same lift."""
    best, dates = _session_lift_e1rms(conn)
    history: dict[str, list[tuple[dt.date, float]]] = defaultdict(list)
    for sid, exercises in best.items():
        day = dt.date.fromisoformat(dates[sid])
        for exercise, value in exercises.items():
            history[exercise].append((day, value))
    for exercise in history:
        history[exercise].sort()
    cutoff = dt.date.fromisoformat(on_date) - dt.timedelta(days=lookback_days)
    points = []
    for sid, exercises in best.items():
        day = dt.date.fromisoformat(dates[sid])
        if not (cutoff <= day <= dt.date.fromisoformat(on_date)):
            continue
        ratios = []
        for exercise, actual in exercises.items():
            prior = [
                value for prior_day, value in history[exercise]
                if day - dt.timedelta(days=84) <= prior_day < day
            ]
            if prior:
                ratios.append(actual / max(prior))
        if ratios:
            points.append({
                "date": dates[sid],
                "ratio": round(statistics.median(ratios), 3),
                "lifts": len(ratios),
                "session_id": sid,
            })
    points.sort(key=lambda row: row["date"])
    return points


def dashboard(conn, on_date: str | None = None, *, weeks: int = 8,
              include_session_ids: bool = False) -> dict:
    day = on_date or dt.date.today().isoformat()
    sessions = conn.execute(
        "SELECT COUNT(*) AS n FROM session WHERE occurred_on <= ? AND voided = 0", (day,)
    ).fetchone()[0]
    feedback = conn.execute(
        """
        SELECT COUNT(DISTINCT feedback.session_id) AS n
         FROM session_feedback AS feedback
          JOIN session ON session.session_id = feedback.session_id
         WHERE feedback.srpe IS NOT NULL
           AND session.occurred_on <= ? AND session.voided = 0
           AND NOT EXISTS (
               SELECT 1 FROM session_feedback AS newer
                WHERE newer.session_id = feedback.session_id
                  AND (newer.recorded_at > feedback.recorded_at
                       OR (newer.recorded_at = feedback.recorded_at
                           AND newer.feedback_id > feedback.feedback_id))
           )
        """,
        (day,),
    ).fetchone()[0]
    points = performance_points(conn, day)
    latest = points[-1] if points else None
    median = statistics.median([p["ratio"] for p in points]) if points else None
    rust_enabled = ResolverSettings.load(conn, day).rust_enabled
    volume = volume_feature.compute(
        _sets(conn), on_date=day, judge_landmarks=not rust_enabled
    )
    if rust_enabled:
        core = rust_volume.read_only_volume_facts(
            conn, day, schedule_mod.next_session_type(conn, day)
        )
        landmarks = {
            str(row.get("group")): row
            for row in core.get("under_mev") or []
            if isinstance(row, dict)
        }
        for row in volume.get("patterns") or []:
            fact = landmarks.get(str(row.get("group") or row.get("pattern")))
            if fact is not None:
                row["status"] = fact.get("status", row.get("status"))
                row["group_average"] = fact.get("average_sets")
                row["core_average"] = fact.get("average_sets")
    symptom = queries.latest_symptom(conn, day)
    end = dt.date.fromisoformat(day)
    attendance = attendance_feature.summary(
        conn, start=end - dt.timedelta(days=7 * weeks - 1), end=end, weeks=weeks,
        include_session_ids=include_session_ids,
    )
    return {
        "on_date": day,
        "coverage": {
            "sessions": sessions,
            "with_srpe": feedback,
            "pct": round(100 * feedback / sessions, 1) if sessions else 0.0,
        },
        "performance": {
            "points": points[-12:],
            "latest": latest,
            "median_ratio": round(median, 3) if median is not None else None,
            "n": len(points),
        },
        "volume": [
            {
                **{
                    "pattern": row["pattern"],
                    "average": row["average"],
                    "status": row["status"],
                    "mrv": row["mrv"],
                },
                **({"core_average": row["core_average"]} if "core_average" in row else {}),
            }
            for row in volume["patterns"]
        ],
        "volume_sessions": volume.get("source_sessions") or [],
        "back": {
            "level": symptom["level"] if symptom else None,
            "date": symptom["logged_on"] if symptom else None,
        },
        "symptoms": _recent_symptoms(conn),
        "attendance": attendance,
        "note": "Descriptive monitoring only; no prescription change.",
    }


def _sets(conn):
    import pandas as pd
    cursor = conn.execute(
        """
        SELECT occurred_on AS date, session_id, exercise_id, load_kg, reps, rir,
               is_working_set
          FROM clean_set
         WHERE voided = 0 AND NOT EXISTS (SELECT 1 FROM session sess WHERE sess.session_id = clean_set.session_id AND sess.voided = 1) AND NOT EXISTS (SELECT 1 FROM clean_set child WHERE child.supersedes_id = clean_set.set_id)
        """
    )
    columns = [description[0] for description in cursor.description]
    return pd.DataFrame([dict(zip(columns, row, strict=False)) for row in cursor.fetchall()])

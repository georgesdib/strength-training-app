"""Descriptive multi-week outcome review.

This is a read-only report. It does not rank, predict, change a prescription or claim that a
change was caused by training.
"""

from __future__ import annotations

import datetime as dt
import statistics
from collections import defaultdict

import pandas as pd

from strength_coach.domain.symptoms import flare_from
from strength_coach.features import attendance as attendance_feature
from strength_coach.features import cardio_metrics, readiness_score, strength_trend, training_day, volume
from strength_coach.features import measurements as measurements_feature
from strength_coach.rules import RuleContext, evaluate, load_document
from strength_coach.store import queries
from strength_coach.utils import exercises

WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _cardio_context(conn, weeks: int, end: dt.date) -> dict:
    """Cardio context for the longevity review, read from the imported corpus.

    Manual logging was retired: there is one activity history, and it is what HealthKit recorded.
    Coverage travels with the numbers so imported minutes are never presented as uniformly measured.
    """
    summary = cardio_metrics.activity_summary(conn, weeks=weeks, as_of=end.isoformat())
    weekly = {week["iso_week"]: week["equivalent_minutes"] for week in summary["weeks"]}
    totals = summary["years"]
    card = cardio_metrics.dashboard_card(summary)
    return {
        "weekly_minutes": weekly,
        "rolling_4w_average": card["average_weekly_minutes"],
        "weeks_with_data": len(weekly),
        "sessions": card["sessions"],
        "total_minutes": round(sum(week["total_minutes"] for week in summary["weeks"]), 1),
        "equivalent_minutes": round(sum(week["equivalent_minutes"] for week in summary["weeks"]), 1),
        "resistance_minutes": round(
            sum(week["resistance_minutes"] for week in summary["weeks"]), 1
        ),
        "unclassified_minutes": round(
            sum(week["unclassified_minutes"] for week in summary["weeks"]), 1
        ),
        "classified_share": (
            round(1 - sum(week["unclassified_minutes"] for week in summary["weeks"])
                  / max(sum(week["total_minutes"] for week in summary["weeks"]), 1), 3)
        ),
        "reference_min": card["reference_min"],
        "reference_max": card["reference_max"],
        "source": "recorded activity (HealthKit import and phone sync)",
        "coverage_years": {year: totals[year]["classified_share"] for year in totals},
    }
MEASUREMENT_KEYS = (
    "steps_per_day", "sitting_hours_per_day", "bodyweight_kg", "body_fat_pct",
    "grip_strength_right_kg", "grip_strength_left_kg", "vo2max", "sit_to_stand_5_s",
)


def _window(on_date: str | None, weeks: int) -> tuple[dt.date, dt.date]:
    end = dt.date.fromisoformat(on_date) if on_date else dt.date.today()
    return end - dt.timedelta(days=7 * weeks - 1), end


def _sets(conn, start: dt.date, end: dt.date) -> pd.DataFrame:
    from strength_coach.analytics import core as derived_core

    if derived_core.ensure(conn):
        return derived_core.set_frame(
            conn, start=start.isoformat(), end=end.isoformat()
        )
    cursor = conn.execute(
        """
        SELECT occurred_on AS date, session_id, exercise_id, load_kg, reps, rir,
               is_working_set
          FROM clean_set
         WHERE occurred_on BETWEEN ? AND ?
           AND voided = 0 AND NOT EXISTS (SELECT 1 FROM session sess WHERE sess.session_id = clean_set.session_id AND sess.voided = 1) AND NOT EXISTS (SELECT 1 FROM clean_set child WHERE child.supersedes_id = clean_set.set_id)
        """,
        (start.isoformat(), end.isoformat()),
    )
    columns = [description[0] for description in cursor.description]
    return pd.DataFrame([dict(zip(columns, row, strict=False)) for row in cursor.fetchall()])


def _strength(conn, sets: pd.DataFrame, start: dt.date, end: dt.date) -> dict:
    taxonomy = exercises.taxonomy().entities
    entities = {k: v for k, v in taxonomy.items() if v.get("main_lift")}
    frame = sets[sets["is_working_set"].astype(bool)] if not sets.empty else sets
    lifts = []
    for exercise_id in sorted(entities):
        points = strength_trend.observations(
            conn, exercise_id, start.isoformat(), end.isoformat(),
        )
        if not points:
            continue
        values = [point.estimate.kg for point in points]
        first, last = values[0], values[-1]
        change = round(last - first, 2)
        lifts.append({
            "exercise_id": exercise_id,
            "n": len(values),
            "first_on": points[0].date,
            "first_e1rm": round(first, 1),
            "last_on": points[-1].date,
            "last_e1rm": round(last, 1),
            "change_kg": change,
            "change_pct": round(100 * change / first, 1) if first else None,
            "best_e1rm": round(max(values), 1),
        })

    sessions = queries.sessions(conn, start=start.isoformat(), end=end.isoformat())
    days = training_day.group(conn, start=start.isoformat(), end=end.isoformat())
    session_ids = set(sessions["session_id"].astype(str)) if not sessions.empty else set()
    feedback = {}
    for row in queries.session_feedback_all(conn):
        if str(row["session_id"]) in session_ids:
            feedback[str(row["session_id"])] = row
    srpe = [float(row["srpe"]) for row in feedback.values() if row.get("srpe") is not None]
    duration = [float(row["duration_min"]) for row in feedback.values()
                if row.get("duration_min") is not None]

    patterns = _weekly_pattern_volume(frame, start, end)
    return {
        "main_lifts": lifts,
        "sessions": len(days),
        "session_type_counts": {
            name: sum(1 for day in days if day["session_type"] == name)
            for name in sorted({day["session_type"] for day in days})
        },
        "sRPE": {
            "n": len(srpe), "average": round(statistics.mean(srpe), 2) if srpe else None,
        },
        "duration": {
            "n": len(duration),
            "average_min": round(statistics.mean(duration), 1) if duration else None,
            "measured_sessions": sum(
                1 for day in days if day.get("duration_basis") == "measured"
            ),
        },
        "volume": patterns,
        "note": "Eligible raw formula e1RM estimates use the best observation per exact exercise and training day; change is descriptive.",
    }


def _weekly_pattern_volume(frame: pd.DataFrame, start: dt.date, end: dt.date) -> list[dict]:
    """Hard-set volume by the volume ledger's landmark key, with the exact patterns inside it.

    The raw taxonomy pattern is the wrong unit for a volume review: it splits a lift from its
    variants even where the ledger's MEV/MRV landmarks combine them. `volume_target_key` is the
    same mapping the weekly ledger and volume budget use, so the two views agree. The exact
    patterns stay in the row for drill-down.

    `average_per_week` divides by the weeks that had any training (the ledger's `unknown`
    coverage convention), not by the whole report window, and `weeks_observed` states that
    denominator so a week without training is not read as a volume collapse.
    """
    if frame.empty:
        return []
    taxonomy = exercises.taxonomy().entities
    work = frame.copy()
    work["pattern"] = work["exercise_id"].map(
        lambda value: exercises.pattern_of(taxonomy.get(str(value)))
    )
    work = work[work["pattern"].notna()]
    if work.empty:
        return []
    work["group"] = work["pattern"].map(volume.volume_target_key)
    work["date"] = pd.to_datetime(work["date"])
    work["week"] = work["date"].dt.strftime("%G-W%V")
    weeks = sorted(work["week"].unique())
    per_week = work.groupby(["week", "group"]).size().reset_index(name="sets")
    per_pattern = work.groupby(["group", "pattern"]).size().reset_index(name="sets")
    out = []
    for group in sorted(work["group"].unique()):
        rows = per_week[per_week["group"] == group]
        patterns = per_pattern[per_pattern["group"] == group]
        total = int(rows["sets"].sum())
        out.append({
            "group": str(group),
            "total_sets": total,
            "weeks_present": int(rows["week"].nunique()),
            "weeks_observed": len(weeks),
            "average_per_week": round(total / len(weeks), 2) if weeks else None,
            "patterns": {
                str(row.pattern): int(row.sets)
                for row in patterns.itertuples(index=False)
            },
        })
    return out


def _attendance(conn, start: dt.date, end: dt.date, weeks: int) -> dict:
    return attendance_feature.summary(conn, start=start, end=end, weeks=weeks)


def _readiness(conn, start: dt.date, end: dt.date) -> dict:
    scores = []
    statuses = defaultdict(int)
    day = start
    while day <= end:
        assessment = readiness_score.compute(conn, day.isoformat())
        statuses[assessment.status] += 1
        if assessment.status == "ready" and assessment.score is not None:
            scores.append(float(assessment.score))
        day += dt.timedelta(days=1)
    return {
        "n_ready": len(scores),
        "average": round(statistics.mean(scores), 3) if scores else None,
        "first": scores[0] if scores else None,
        "last": scores[-1] if scores else None,
        "statuses": dict(statuses),
        "fields": _readiness_fields(conn, start, end),
        "note": "missing readiness is unknown, not zero",
    }


def _readiness_fields(conn, start: dt.date, end: dt.date) -> dict:
    """Trend for the subjective fields used in the readiness score."""
    fields = ("sleep", "energy", "stress", "soreness")
    out = {}
    day = start
    values: dict[str, list[float]] = {field: [] for field in fields}
    while day <= end:
        data = queries.readiness_day(conn, day.isoformat()) or {}
        for field in fields:
            try:
                number = float(data.get(field))
            except (TypeError, ValueError):
                continue
            if 1 <= number <= 5:
                values[field].append(number)
        day += dt.timedelta(days=1)
    for field, series in values.items():
        out[field] = {
            "n": len(series),
            "first": series[0] if series else None,
            "last": series[-1] if series else None,
            "average": round(statistics.mean(series), 2) if series else None,
        }
    return out


def _symptoms(conn, start: dt.date, end: dt.date) -> dict:
    rows = queries.symptom_entries(conn, since=start.isoformat())
    by_region: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        if str(row["logged_on"]) > end.isoformat():
            continue
        by_region[str(row["region"])].append(row)
    regions = {}
    for region, entries in by_region.items():
        flares = sum(
            1 for row in entries
            if flare_from(int(row["level"]), row.get("settled_within_48h")) is True
        )
        regions[region] = {
            "readings": len(entries),
            "flares": flares,
            "latest_level": entries[-1]["level"],
            "latest_on": str(entries[-1]["logged_on"]),
        }
    return {
        "regions": regions,
        "note": "absence of a symptom entry is unknown, not a claim of no flare",
    }


def _spinal(conn, start: dt.date, end: dt.date) -> dict:
    context = RuleContext.from_store(conn, end=end.isoformat())
    document = load_document()
    verdict = evaluate(document, context).verdict("PRG-SPINE-001")
    details = verdict.details or {}
    costs = details.get("weighted_costs", {}) or {}
    cap = float(details.get("cap", 3))
    weeks = {}
    for week, cost in costs.items():
        try:
            monday = dt.date.fromisocalendar(int(week[:4]), int(week[6:]), 1)
        except (TypeError, ValueError):
            continue
        if start <= monday <= end:
            weeks[week] = float(cost)
    breaches = [week for week, cost in weeks.items() if cost > cap]
    return {
        "cap": cap,
        "weeks": weeks,
        "breaches": breaches,
        "weeks_at_cap": [week for week, cost in weeks.items() if cost == cap],
        "note": "ordinal weighted sum; at-cap is not a breach",
    }


def _deloads(conn, start: dt.date, end: dt.date) -> dict:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='prescription_modifier'"
    ).fetchone()
    if exists is None:
        return {"n": None, "items": [], "note": "modifier provenance table absent"}
    rows = conn.execute(
        "SELECT modifier_key, applied_on, detail_json FROM prescription_modifier "
        "WHERE modifier_key = 'MOD-DELOAD-001' AND applied_on BETWEEN ? AND ? "
        "ORDER BY applied_on",
        (start.isoformat(), end.isoformat()),
    ).fetchall()
    return {
        "n": len(rows),
        "items": [dict(row) for row in rows],
        "note": "from prescription_modifier; web prescriptions may not be persisted",
    }


def _coverage(strength: dict, readiness: dict, symptoms: dict, deloads: dict) -> dict:
    return {
        "strength_lifts": len(strength["main_lifts"]),
        "sessions": strength["sessions"],
        "readiness_ready_days": readiness["n_ready"],
        "sRPE_sessions": strength["sRPE"]["n"],
        "duration_sessions": strength["duration"]["n"],
        "symptom_regions": len(symptoms["regions"]),
        "deload_modifiers": deloads["n"],
    }


def report(conn, *, weeks: int = 8, on_date: str | None = None) -> dict:
    if weeks <= 0 or weeks > 52:
        raise ValueError("weeks must be between 1 and 52")
    start, end = _window(on_date, weeks)
    sets = _sets(conn, start, end)
    strength = _strength(conn, sets, start, end)
    attendance = _attendance(conn, start, end, weeks)
    readiness = _readiness(conn, start, end)
    symptoms = _symptoms(conn, start, end)
    spinal = _spinal(conn, start, end)
    deloads = _deloads(conn, start, end)
    cardio = _cardio_context(conn, weeks, end)
    measured = measurements_feature.summary(conn)
    metrics = {row["key"]: row for row in measured if row["key"] in MEASUREMENT_KEYS}

    return {
        "window": {
            "weeks": weeks, "from": start.isoformat(), "to": end.isoformat(),
        },
        "strength": {
            **strength,
            "attendance": attendance,
            "readiness": readiness,
            "symptoms": symptoms,
            "spinal": spinal,
            "deloads": deloads,
        },
        "longevity": {
            "cardio": cardio,
            "measurements": metrics,
            "readiness": readiness,
            "symptoms": symptoms,
            "note": ("cardio and measurements are captured context; not prescribed. "
                     "WHO minutes are a general reference, not a personalised target."),
        },
        "coverage": _coverage(strength, readiness, symptoms, deloads),
        "references": {
            "sessions": strength["sessions"],
            "rules": ["PRG-SPINE-001", "MOD-FAT-001", "MOD-GAP-001",
                      "MOD-DELOAD-001", "MOD-VOL-001", "MOD-VOL-002"],
            "measurements": sorted(metrics),
        },
        "note": "Descriptive review only. No causal claim, no prescription change.",
    }

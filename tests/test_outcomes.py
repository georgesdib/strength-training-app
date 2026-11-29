"""The outcome review is descriptive and read-only."""

from __future__ import annotations

import datetime as dt

import pandas as pd
from conftest import make_readiness, make_training

from strength_coach.features import outcomes
from strength_coach.store import db, importer, repositories


def _store(rows=None):
    if rows is None:
        rows = [
        {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-08", "Exercise": "Safety Squat Bar", "Weight_Used": "105",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-15", "Exercise": "Safety Squat Bar", "Weight_Used": "110",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "80",
         "RIR": "2", "Reps_Done": "5"},
    ]
    training = make_training(rows)
    readiness = make_readiness([{"Date": d, "Sleep": 4, "Energy": 4, "Mood": 4}
                                for d in ("2024-01-01", "2024-01-08", "2024-01-15")])
    store = db.Store(":memory:")
    importer.import_export(
        store.connection, training, readiness,
        training_sha256=importer.sha256_frame(training),
        readiness_sha256=importer.sha256_frame(readiness),
    )
    repositories.append_athlete_profile(
        store.connection, effective_from="2024-01-01", sessions_per_week_target=3,
    )
    return store


def test_outcome_review_reports_strength_and_coverage():
    store = _store()
    try:
        conn = store.connection
        before = conn.execute("SELECT COUNT(*) FROM prescription").fetchone()[0]
        report = outcomes.report(conn, weeks=8, on_date="2024-01-31")
        after = conn.execute("SELECT COUNT(*) FROM prescription").fetchone()[0]
        assert before == after
        assert report["window"]["weeks"] == 8
        lifts = {row["exercise_id"]: row for row in report["strength"]["main_lifts"]}
        assert lifts["ssb_squat"]["n"] == 3
        assert lifts["ssb_squat"]["change_kg"] > 0
        assert report["strength"]["attendance"]["target"] == 24
        assert report["strength"]["attendance"]["completed"] == 3
        assert report["coverage"]["strength_lifts"] == 2
        assert report["longevity"]["cardio"]["sessions"] == 0
        assert report["longevity"]["readiness"]["fields"]["sleep"]["n"] == 3
        # Empty weeks are real weeks with zero minutes, so the four-week average is 0, not None.
        assert report["longevity"]["cardio"]["rolling_4w_average"] == 0.0
        assert report["note"].startswith("Descriptive")
    finally:
        store.close()


def test_weekly_volume_groups_by_the_volume_ledger_key():
    frame = pd.DataFrame([
        {"date": "2024-01-01", "exercise_id": "ssb_squat"},
        {"date": "2024-01-08", "exercise_id": "split_squat"},
        {"date": "2024-01-09", "exercise_id": "split_squat"},
        {"date": "2024-01-08", "exercise_id": "bench_press"},
        {"date": "2024-01-09", "exercise_id": "pushups_chest_emphasis"},
        {"date": "2024-01-08", "exercise_id": "trap_bar_deadlift"},
        {"date": "2024-01-09", "exercise_id": "single_leg_db_rdl"},
        {"date": "2024-01-10", "exercise_id": "nordic_curl"},
        {"date": "2024-01-11", "exercise_id": "medicine_ball_chest_pass"},
    ])
    rows = outcomes._weekly_pattern_volume(
        frame, dt.date(2024, 1, 7), dt.date(2024, 1, 14)
    )
    groups = {row["group"]: row for row in rows}

    squat = groups["squat"]
    assert squat["patterns"] == {"squat": 1, "squat_unilateral": 2}
    assert squat["total_sets"] == 3
    assert squat["weeks_present"] == 2
    assert squat["weeks_observed"] == 2
    assert squat["average_per_week"] == 1.5

    push = groups["horizontal_push"]
    assert push["patterns"] == {
        "horizontal_push": 1,
        "horizontal_push_bw": 1,
    }

    # The ledger deliberately keeps hinge_unilateral separate, while eccentric hamstrings count
    # toward knee flexion and a power throw counts toward the power bucket.
    assert groups["hinge"]["patterns"] == {"hinge": 1}
    assert groups["hinge_unilateral"]["patterns"] == {"hinge_unilateral": 1}
    assert groups["knee_flexion"]["patterns"] == {"hamstring_eccentric": 1}
    assert groups["power_jump"]["patterns"] == {"power_throw": 1}
    assert all(row["weeks_observed"] == 2 for row in rows)


def test_outcome_review_marks_missing_data_unknown():
    store = db.Store(":memory:")
    try:
        report = outcomes.report(store.connection, weeks=8, on_date="2024-01-31")
        assert report["strength"]["main_lifts"] == []
        assert report["strength"]["sRPE"]["average"] is None
        assert report["strength"]["duration"]["average_min"] is None
        assert report["strength"]["symptoms"]["regions"] == {}
        assert report["strength"]["attendance"]["completed"] == 0
    finally:
        store.close()


def test_outcomes_strength_uses_best_eligible_observation_per_training_day():
    from strength_coach.features import strength_trend

    store = _store([
        {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "110",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-08", "Exercise": "Safety Squat Bar", "Weight_Used": "105",
         "RIR": "2", "Reps_Done": "5"},
    ])
    try:
        report = outcomes.report(store.connection, weeks=8, on_date="2024-01-31")
        canonical = strength_trend.observations(
            store.connection, "ssb_squat", "2023-12-07", "2024-01-31",
        )
    finally:
        store.close()
    lift = next(row for row in report["strength"]["main_lifts"] if row["exercise_id"] == "ssb_squat")
    assert lift["n"] == len(canonical) == 2
    assert lift["first_on"] == canonical[0].date == "2024-01-01"
    assert lift["first_e1rm"] == round(canonical[0].estimate.kg, 1)
    assert lift["best_e1rm"] == max(round(point.estimate.kg, 1) for point in canonical)


def test_modifier_provenance_is_extracted_without_guessing():
    from types import SimpleNamespace

    from strength_coach.features import prescription_provenance

    prescription = SimpleNamespace(
        for_date="2024-01-01",
        notes={"deload": {"reason": "test"}, "fatigue_trigger": "sleep"},
        items=[
            SimpleNamespace(exercise_id="ssb_squat",
                            rationale_refs=("MOD-DELOAD-001", "MOD-FAT-001")),
        ],
    )
    events = dict(prescription_provenance.extract(prescription))
    assert set(events) == {"MOD-DELOAD-001", "MOD-FAT-001"}
    assert "ssb_squat" in events["MOD-DELOAD-001"]["items"]

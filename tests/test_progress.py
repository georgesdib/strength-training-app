"""The descriptive progress dashboard reads, but never changes, a prescription."""

from __future__ import annotations

from conftest import make_training

from strength_coach.features import progress, weekly
from strength_coach.store import db, importer, repositories


def test_dashboard_reports_coverage_performance_and_volume():
    rows = [
        {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-08", "Exercise": "Trap Bar Deadlift", "Weight_Used": "155",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-15", "Exercise": "Trap Bar Deadlift", "Weight_Used": "160",
         "RIR": "2", "Reps_Done": "5"},
    ]
    training = make_training(rows)
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        repositories.append_session_feedback(
            store.connection, session_id="2024-01-08", srpe=6, duration_min=None,
        )
        repositories.append_session_feedback(
            store.connection, session_id="2024-01-15", srpe=8, duration_min=50,
        )
        repositories.append_athlete_profile(
            store.connection, effective_from="2024-01-01",
            sessions_per_week_target=3,
        )
        report = progress.dashboard(store.connection, "2024-01-08")
    finally:
        store.close()
    assert report["coverage"]["with_srpe"] == 1
    assert report["coverage"]["pct"] == 50.0
    assert report["performance"]["n"] == 1
    assert report["performance"]["latest"]["ratio"] > 1.0
    assert any(row["pattern"] == "hinge" for row in report["volume"])
    assert report["attendance"]["completed"] == 2
    assert report["attendance"]["target"] == 24
    assert report["attendance"]["families"]["hinge"] == 2
    assert report["attendance"]["injury_free_weeks"] is None
    assert report["symptoms"] == []


def test_dashboard_lists_recent_symptoms_across_regions():
    training = make_training([
        {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
         "RIR": "2", "Reps_Done": "5"},
    ])
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        repositories.append_symptom(
            store.connection, logged_on="2024-01-06", timing="pre_session",
            region="low_back", level=2,
        )
        repositories.append_symptom(
            store.connection, logged_on="2024-01-07", timing="pre_session",
            region="knee", level=1,
        )
        # A level-0 reading is "none": a region that never logged above it has nothing to
        # report, so it must not appear in the list.
        repositories.append_symptom(
            store.connection, logged_on="2024-01-08", timing="pre_session",
            region="shoulder", level=0,
        )
        report = progress.dashboard(store.connection, "2024-01-08")
    finally:
        store.close()
    assert [row["region"] for row in report["symptoms"]] == ["knee", "low_back"]
    assert [row["severity"] for row in report["symptoms"]] == ["Mild", "Moderate"]
    assert report["symptoms"][0]["region_label"] == "Knee"
    assert report["symptoms"][0]["date"] == "2024-01-07"
    assert report["back"]["level"] == 2


def test_dashboard_drops_a_region_after_a_none_reading():
    """Clearing a symptom retires the region: the list is current state, not history."""
    training = make_training([
        {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
         "RIR": "2", "Reps_Done": "5"},
    ])
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        repositories.append_symptom(
            store.connection, logged_on="2024-01-06", timing="pre_session",
            region="low_back", level=2,
        )
        repositories.append_symptom(
            store.connection, logged_on="2024-01-07", timing="pre_session",
            region="low_back", level=0,
        )
        report = progress.dashboard(store.connection, "2024-01-07")
    finally:
        store.close()
    assert report["symptoms"] == []
    # The rules already read the latest reading, so the cleared back stops hurting readiness.
    assert report["back"]["level"] == 0


def test_dashboard_uses_the_latest_reading_per_region():
    """One row per region, carrying the newest reading; same-day ties fall back to log order."""
    training = make_training([
        {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
         "RIR": "2", "Reps_Done": "5"},
    ])
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        repositories.append_symptom(
            store.connection, logged_on="2024-01-06", timing="pre_session",
            region="knee", level=1,
        )
        repositories.append_symptom(
            store.connection, logged_on="2024-01-07", timing="pre_session",
            region="knee", level=3,
        )
        repositories.append_symptom(
            store.connection, logged_on="2024-01-07", timing="post_session",
            region="low_back", level=1,
        )
        report = progress.dashboard(store.connection, "2024-01-07")
    finally:
        store.close()
    assert [row["region"] for row in report["symptoms"]] == ["low_back", "knee"]
    assert [row["severity"] for row in report["symptoms"]] == ["Mild", "Severe"]
    assert report["symptoms"][1]["date"] == "2024-01-07"
    assert report["symptoms"][1]["level"] == 3


def test_weekly_history_reports_rir_tonnage_and_missing_weeks():
    rows = [
        {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "150",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": "2024-01-08", "Exercise": "Trap Bar Deadlift", "Weight_Used": "155",
         "RIR": "1", "Reps_Done": "5"},
        {"Date": "2024-01-15", "Exercise": "Trap Bar Deadlift", "Weight_Used": "160",
         "RIR": "3", "Reps_Done": "4"},
    ]
    store = db.Store(":memory:")
    try:
        training = make_training(rows)
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        report = weekly.history(store.connection, "2024-01-15", weeks=3)
    finally:
        store.close()
    assert len(report["weeks"]) == 3
    assert report["weeks"][0]["working_sets"] == 1
    assert report["weeks"][0]["rir"]["observed_sets"] == 1
    assert report["weeks"][0]["tonnage_kg"] == 750.0
    assert report["weeks"][0]["tonnage"]["coverage"] == 1.0
    assert report["missing_weeks"] == []


def test_injury_free_state_persists_until_another_log():
    import datetime as dt

    from strength_coach.features import attendance

    store = db.Store(":memory:")
    try:
        repositories.append_symptom(
            store.connection, logged_on="2024-01-03", timing="pre_session",
            region="low_back", level=0,
        )
        repositories.append_symptom(
            store.connection, logged_on="2024-01-10", timing="pre_session",
            region="low_back", level=3,
        )
        result = attendance.summary(
            store.connection, start=dt.date(2024, 1, 1), end=dt.date(2024, 1, 28),
            weeks=4, target_per_week=3,
        )
    finally:
        store.close()
    # Week 1 is free; the week-2 injury persists through week 4 (no recovery log).
    assert result["injury_free_weeks"] == 1


def test_injury_free_uses_the_latest_entry_not_the_worst():
    import datetime as dt

    from strength_coach.features import attendance

    store = db.Store(":memory:")
    try:
        # A flare followed by a same-day resolution is a resolved state. Taking the maximum
        # level for the day would wrongly keep the whole week flared.
        repositories.append_symptom(
            store.connection, logged_on="2024-01-03", timing="pre_session",
            region="low_back", level=3,
        )
        repositories.append_symptom(
            store.connection, logged_on="2024-01-03", timing="post_session",
            region="low_back", level=0,
        )
        result = attendance.summary(
            store.connection, start=dt.date(2024, 1, 1), end=dt.date(2024, 1, 7),
            weeks=1, target_per_week=3,
        )
    finally:
        store.close()
    assert result["injury_free_weeks"] == 1


def test_injury_free_carries_a_region_flared_before_the_window():
    import datetime as dt

    from strength_coach.features import attendance

    store = db.Store(":memory:")
    try:
        # The back flares before the window and is never resolved; a knee entry inside the
        # window is the only row the query returns. The carried-in state must keep the week
        # from counting as free.
        repositories.append_symptom(
            store.connection, logged_on="2024-01-03", timing="pre_session",
            region="low_back", level=3,
        )
        repositories.append_symptom(
            store.connection, logged_on="2024-01-10", timing="pre_session",
            region="knee", level=0,
        )
        result = attendance.summary(
            store.connection, start=dt.date(2024, 1, 8), end=dt.date(2024, 1, 14),
            weeks=1, target_per_week=3,
        )
    finally:
        store.close()
    assert result["injury_free_weeks"] == 0


def test_injury_free_counts_only_complete_calendar_weeks():
    import datetime as dt

    from strength_coach.features import attendance

    store = db.Store(":memory:")
    try:
        repositories.append_symptom(
            store.connection, logged_on="2024-01-03", timing="pre_session",
            region="low_back", level=0,
        )
        # Wednesday to the following Tuesday: seven days, but no complete Monday-Sunday week.
        result = attendance.summary(
            store.connection, start=dt.date(2024, 1, 3), end=dt.date(2024, 1, 9),
            weeks=1, target_per_week=3,
        )
    finally:
        store.close()
    assert result["injury_free_weeks"] == 0


def test_an_active_region_keeps_the_week_flared_when_another_resolves():
    import datetime as dt

    from strength_coach.features import attendance

    store = db.Store(":memory:")
    try:
        repositories.append_symptom(
            store.connection, logged_on="2024-01-03", timing="pre_session",
            region="low_back", level=0,
        )
        repositories.append_symptom(
            store.connection, logged_on="2024-01-03", timing="pre_session",
            region="knee", level=2,
        )
        result = attendance.summary(
            store.connection, start=dt.date(2024, 1, 1), end=dt.date(2024, 1, 7),
            weeks=1, target_per_week=3,
        )
    finally:
        store.close()
    assert result["injury_free_weeks"] == 0

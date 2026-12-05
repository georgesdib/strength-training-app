"""Per-set heart-rate recovery is display-only and never invents a value."""

from __future__ import annotations

from conftest import make_readiness, make_training

from strength_coach import history
from strength_coach.features import hr_recovery
from strength_coach.store import db, importer


def _imported_store() -> db.Store:
    store = db.Store(":memory:")
    training = make_training([
        {"Date": "2024-01-01", "Exercise": "Competition Bench Press",
         "Weight_Used": "80", "RIR": "2", "Reps_Done": "5"},
    ])
    readiness = make_readiness([{"Date": "2024-01-01"}])
    importer.import_export(
        store.connection, training, readiness,
        training_sha256=importer.sha256_frame(training),
        readiness_sha256=importer.sha256_frame(readiness),
    )
    return store


def test_an_imported_session_has_no_recovery_values():
    # No linked workout, no samples: every set reports absent, and the session reports null.
    store = _imported_store()
    try:
        session_id = history.list_sessions(store.connection)["sessions"][0]["session_id"]
        detail = history.detail(store.connection, session_id)
    finally:
        store.close()
    assert detail["hr_recovery"] is None
    assert detail["exercise_heart_rates"] == []
    assert detail["sets"]
    assert all(item["hrr60_bpm"] is None for item in detail["sets"])


def test_exercise_heart_rate_is_average_and_peak_over_the_exercise_block():
    store = _imported_store()
    try:
        conn = store.connection
        session_id = history.list_sessions(conn)["sessions"][0]["session_id"]
        exercise_id = history.detail(conn, session_id)["sets"][0]["exercise_id"]
        conn.execute(
            "UPDATE session SET workout_id = 'w-hr' WHERE session_id = ?", (session_id,)
        )
        conn.execute(
            "INSERT INTO external_workout (external_workout_id, external_key, origin,"
            " activity_type, started_at, ended_at, duration_s, source_name, imported_at)"
            " VALUES ('w-hr', ?, 'healthkit', 'HKWorkoutActivityTypeTraditionalStrengthTraining',"
            " '2024-01-01T18:00:00+00:00', '2024-01-01T18:20:00+00:00', 1200, 'Apple Watch',"
            " '2024-01-01T18:25:00+00:00')",
            (b"\x02" * 16,),
        )
        conn.execute(
            "INSERT INTO workout_link (link_id, external_workout_id, session_id, action, method,"
            " band_version) VALUES ('l-hr', 'w-hr', ?, 'link', 'manual', 'link_v1')",
            (session_id,),
        )
        conn.execute(
            "INSERT INTO workout_session (workout_id, for_date, session_type, status, plan_json,"
            " readiness_json, started_at) VALUES ('w-hr', '2024-01-01', 'squat', 'completed',"
            " '[]', '{}', '2024-01-01T18:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO workout_set (set_id, workout_id, exercise_id, set_index,"
            " prescription_item_index) VALUES (1, 'w-hr', ?, 1, 0)",
            (exercise_id,),
        )
        for event_id, event_type, when in (
            ("e-start", "exercise_started", "2024-01-01T18:00:05+00:00"),
            ("e-end", "exercise_completed", "2024-01-01T18:10:00+00:00"),
        ):
            conn.execute(
                "INSERT INTO workout_execution_event (event_id, workout_id, event_type,"
                " plan_item_index, occurred_at, received_at, device_id) VALUES (?, 'w-hr', ?, 0,"
                " ?, ?, 'watch')",
                (event_id, event_type, when, when),
            )
        for index, (sampled_at, value) in enumerate((
            ("2024-01-01T18:01:00+00:00", 120.0),
            ("2024-01-01T18:05:00+00:00", 150.0),
            ("2024-01-01T18:09:00+00:00", 140.0),
        )):
            conn.execute(
                "INSERT INTO health_sample (sample_key, external_workout_id, kind, sampled_at,"
                " value, unit, association, source_name, imported_at) VALUES (?, 'w-hr',"
                " 'heart_rate', ?, ?, 'count/min', 'workout', 'Apple Watch',"
                " '2024-01-01T18:25:00+00:00')",
                (f"h-{index}".encode(), sampled_at, value),
            )
        rates = hr_recovery.exercise_heart_rate(conn, session_id)
        assert rates == [{
            "exercise_id": exercise_id,
            "avg_bpm": 137,
            "max_bpm": 150,
            "samples": 3,
        }]
        assert history.detail(conn, session_id)["exercise_heart_rates"] == rates
        timeline = hr_recovery.history_heart_rate(conn, session_id)
        assert timeline["reason"] is None
        assert len(timeline["series"]) == 3
        assert timeline["blocks"][0]["exercise_id"] == exercise_id
        assert timeline["blocks"][0]["label"]
        assert timeline["blocks"][0]["avg_bpm"] == 137
        assert timeline["blocks"][0]["samples"] == 3
    finally:
        store.close()


def test_history_heart_rate_reports_no_linked_workout():
    store = _imported_store()
    try:
        session_id = history.list_sessions(store.connection)["sessions"][0]["session_id"]
        timeline = hr_recovery.history_heart_rate(store.connection, session_id)
    finally:
        store.close()
    assert timeline is not None
    assert timeline["reason"] == "no_linked_workout"
    assert timeline["series"] == []
    assert timeline["blocks"] == []


def test_exercise_windows_fall_back_to_set_events():
    store = db.Store(":memory:")
    try:
        conn = store.connection
        conn.execute(
            "INSERT INTO workout_session (workout_id, for_date, session_type, status, plan_json,"
            " readiness_json, started_at) VALUES ('w', '2024-01-01', 'squat', 'completed',"
            " '[]', '{}', '2024-01-01T18:00:00+00:00')"
        )
        conn.execute(
            "INSERT INTO workout_set (set_id, workout_id, exercise_id, set_index,"
            " prescription_item_index) VALUES (1, 'w', 'bench_press', 1, 0)"
        )
        conn.execute(
            "INSERT INTO workout_execution_event (event_id, workout_id, event_type,"
            " plan_item_index, set_id, occurred_at, received_at, device_id) VALUES"
            " ('a', 'w', 'set_started', 0, NULL, '2024-01-01T18:00:00+00:00',"
            " '2024-01-01T18:00:00+00:00', 'watch'),"
            " ('b', 'w', 'set_completed', NULL, 1, '2024-01-01T18:05:00+00:00',"
            " '2024-01-01T18:05:00+00:00', 'watch')"
        )
        windows = hr_recovery._exercise_windows(conn, "w")
    finally:
        store.close()
    assert windows == {
        "bench_press": (
            hr_recovery._epoch("2024-01-01T18:00:00+00:00"),
            hr_recovery._epoch("2024-01-01T18:05:00+00:00"),
        )
    }


def test_an_empty_corpus_reports_no_signal():
    store = db.Store(":memory:")
    try:
        report = hr_recovery.report(store.connection)
    finally:
        store.close()
    assert report["sessions"] == 0
    assert report["sets_matched"] == 0
    assert report["coverage"] == 0.0
    assert report["worth_pursuing"] is False
    assert report["caveat"] == hr_recovery.CAVEAT


def test_endpoints_require_a_sample_inside_tolerance():
    series = [(100.0, 150.0), (160.0, 140.0), (220.0, 130.0)]
    assert hr_recovery._endpoint(series, 104.0, 10.0) == 150.0
    assert hr_recovery._endpoint(series, 120.0, 10.0) is None
    assert hr_recovery._nearest(series, 162.0, 15.0) == 140.0
    assert hr_recovery._nearest(series, 190.0, 15.0) is None
    assert hr_recovery._corr([1.0, 2.0], [1.0, 2.0]) is None  # too few points to correlate


def test_the_report_is_plain_json_serialisable():
    import json

    store = db.Store(":memory:")
    try:
        json.dumps(hr_recovery.report(store.connection))
    finally:
        store.close()


def test_final_set_recovery_anchors_on_the_last_set_not_the_finish_tap():
    # Series: 150 bpm at the last set, 128 a minute later, 118 two minutes later. A finish tap
    # three minutes after the set must not be what the number is measured from.
    anchor = 1000.0
    series = [(anchor, 150.0), (anchor + 60.0, 128.0), (anchor + 120.0, 118.0),
              (anchor + 180.0, 110.0)]
    recovery = hr_recovery._after_final_set(series, anchor)
    assert recovery["hr_end_bpm"] == 150
    assert recovery["hrr60_bpm"] == 22
    assert recovery["hrr120_bpm"] == 32
    assert recovery["anchor"] == "last_set_completed"
    assert recovery["caveat"] == hr_recovery.CAVEAT


def test_final_set_recovery_reports_each_horizon_independently():
    anchor = 1000.0
    # No sample near +120 s: the 1-minute value survives, the 2-minute one is absent.
    series = [(anchor, 150.0), (anchor + 60.0, 128.0)]
    recovery = hr_recovery._after_final_set(series, anchor)
    assert recovery["hrr60_bpm"] == 22
    assert recovery["hrr120_bpm"] is None
    # No start sample: nothing is reported at all rather than measured from the wrong point.
    assert hr_recovery._after_final_set([(anchor - 90.0, 150.0)], anchor) is None


def test_a_session_without_samples_reports_no_final_set_recovery():
    store = _imported_store()
    try:
        session_id = history.list_sessions(store.connection)["sessions"][0]["session_id"]
        assert hr_recovery.after_final_set(store.connection, session_id) is None
    finally:
        store.close()



def test_history_rows_carry_a_final_set_slot():
    # The list is where "how did that one end" is asked; a session without samples reports null
    # rather than omitting the key, so the client has one shape to render.
    store = _imported_store()
    try:
        days = history.list_training_days(store.connection, limit=5)
        fragment = days["days"][0]["fragments"][0]
    finally:
        store.close()
    assert "final_set" in fragment
    assert fragment["final_set"] is None


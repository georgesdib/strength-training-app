"""No-session availability and the explicit injury-modified minimum session."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest
from conftest import make_readiness, make_training

from strength_coach import settings_profile
from strength_coach.prescribe import build_prescription, resolver, schedule
from strength_coach.store import db, importer, repositories
from strength_coach.web import ios_plan_worker
from strength_coach.web.server import create_server

DAY = "2024-01-15"
ROWS = [
    {"Date": "2024-01-01", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Competition Bench Press", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "140",
     "RIR": "2", "Reps_Done": "5"},
]
# Everything an upper-body flare would block: the bench support slot, rows, presses.
BLOCKED = (
    "horizontal_push", "horizontal_pull", "vertical_push", "vertical_pull",
)


def _seed(conn, *, block_mains: bool = False, constraint: bool = True) -> None:
    training = make_training(ROWS)
    readiness = make_readiness([{"Date": "2024-01-01"}])
    importer.import_export(
        conn, training, readiness,
        training_sha256=importer.sha256_frame(training),
        readiness_sha256=importer.sha256_frame(readiness),
    )
    repositories.append_athlete_profile(
        conn, effective_from="2024-01-01", sessions_per_week_target=3
    )
    settings_profile.save(
        conn, set_values={"resolver.enabled": True},
        resolver_enable_confirmed=True, effective_from="2024-01-01",
    )
    if not constraint:
        return
    patterns = list(BLOCKED)
    if block_mains:
        patterns += ["squat", "hinge"]
    repositories.append_athlete_constraint(
        conn, kind="contraindication", region="shoulder", severity="hard_exclude",
        forbidden_patterns=patterns, since="2024-01-01",
    )


@pytest.fixture()
def conn():
    store = db.Store(":memory:")
    _seed(store.connection)
    try:
        yield store.connection
    finally:
        store.close()


def test_availability_reports_each_blocked_session(conn):
    detail = schedule.availability(conn, DAY)
    assert set(detail) == set(schedule.SESSION_TYPES)
    assert not any(entry["available"] for entry in detail.values())
    assert all(entry["reason"] for entry in detail.values())
    # The lower-body mains are still eligible, so the scheduler falls back to them.
    assert detail["squat"]["main_lift_available"] is True
    assert detail["squat"]["modified_possible"] is True
    assert detail["bench_squat"]["main_lift_available"] is False
    assert schedule.next_session_type(conn, DAY) in {"squat", "hinge"}


def test_no_main_lift_still_raises_the_typed_error():
    store = db.Store(":memory:")
    try:
        _seed(store.connection, block_mains=True)
        detail = schedule.availability(store.connection, DAY)
        assert all(entry["main_lift_available"] is False for entry in detail.values())
        with pytest.raises(schedule.NoSessionAvailable) as raised:
            schedule.next_session_type(store.connection, DAY)
        assert "no session type is available" in str(raised.value)
        assert raised.value.reasons
    finally:
        store.close()


def test_minimum_session_omits_the_blocked_support_slot(conn):
    prescription = build_prescription(
        conn, for_date=DAY, session_type="squat",
        minimum_session=True, minimum_target_minutes=45, minimum_include_main=True,
    )
    note = prescription.notes["minimum_session"]
    modification = note["modification"]
    # The shoulder entry is a recorded hard constraint, not an active injury signal, so the
    # omission must not claim an injury. The neutral fallback still records the real cause.
    assert modification["cause"] == "constraint"
    assert modification["label"] == "Modified session"
    assert note.get("injury_modified") is not True
    assert "injury_modified" not in prescription.notes
    assert prescription.notes["modified_session"]["cause"] == "constraint"
    assert "bench_support" in {item["slot"] for item in modification["omitted_slots"]}
    assert "horizontal_push" in modification["omitted_required_patterns"]
    assert all(
        item["cause"] == "constraint" and "constraint" in item["reason"]
        for item in modification["omitted_slots"]
    )
    exercised = {item.exercise_id for item in prescription.items}
    assert "ssb_squat" in exercised
    assert not exercised & {
        "bench_press_narrow", "bench_press_pause", "dumbbell_row",
    }


def test_requested_lower_body_session_degrades_and_keeps_the_main_lift(conn):
    from strength_coach.utils import exercises

    prescription = build_prescription(conn, for_date=DAY, session_type="squat")
    # A contraindication is a hard constraint, not an active injury reading: neutral label.
    note = prescription.notes["modified_session"]
    assert note["applied"] is True
    assert note["cause"] == "constraint"
    assert "bench_support" in {item["slot"] for item in note["omitted_slots"]}
    taxonomy = exercises.taxonomy().entities
    patterns = {
        (taxonomy.get(item.exercise_id) or {}).get("pattern")
        for item in prescription.items
    }
    assert "squat" in patterns


def test_an_active_injury_keeps_the_injury_modified_label():
    store = db.Store(":memory:")
    try:
        _seed(store.connection, constraint=False)
        # A fresh level-3 shoulder reading makes the shoulder region active. That, not a
        # recorded hard constraint, is what may label the omission as injury-modified.
        repositories.append_symptom(
            store.connection, logged_on=DAY, timing="pre_session",
            region="shoulder", level=3,
        )
        prescription = build_prescription(
            store.connection, for_date=DAY, session_type="squat"
        )
    finally:
        store.close()
    note = prescription.notes["injury_modified"]
    assert note["cause"] == "injury"
    assert note["label"] == "Injury-modified session"
    assert "modified_session" not in prescription.notes
    assert note["omitted_slots"]
    assert all(item["cause"] == "injury" for item in note["omitted_slots"])


def test_requested_bench_session_still_fails(conn):
    with pytest.raises(resolver.ResolverBuildError):
        build_prescription(conn, for_date=DAY, session_type="bench_squat")


def test_worker_maps_the_failure_to_a_named_code():
    exc = schedule.NoSessionAvailable(DAY, {"squat": "slot 'bench_support'"})
    code, message = ios_plan_worker._build_failure(exc)
    assert code == "no_session_available"
    assert "no session type is available" in message
    details = ios_plan_worker._build_failure_details(exc)
    assert details["reasons"] == {"squat": "slot 'bench_support'"}
    assert details["suggestions"] == list(schedule.NO_SESSION_SUGGESTIONS)
    assert ios_plan_worker._build_failure_details(RuntimeError("boom")) == {}


def test_resolver_preview_returns_409_with_reasons(tmp_path):
    path = tmp_path / "coach.db"
    store = db.Store(path)
    _seed(store.connection, block_mains=True)
    store.close()
    httpd = create_server(path, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        request = urllib.request.Request(
            base + "/api/resolver/preview",
            data=json.dumps({"date": DAY, "session_type": "auto"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as raised:
            urllib.request.urlopen(request)
        body = json.loads(raised.value.read().decode())
        assert raised.value.code == 409
        assert body["code"] == "no_session_available"
        assert set(body["reasons"]) == set(schedule.SESSION_TYPES)
        assert body["suggestions"]
    finally:
        httpd.shutdown()
        httpd.server_close()

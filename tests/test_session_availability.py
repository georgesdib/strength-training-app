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


def _seed(conn) -> None:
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
    repositories.append_athlete_constraint(
        conn, kind="contraindication", region="shoulder", severity="hard_exclude",
        forbidden_patterns=list(BLOCKED), since="2024-01-01",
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
    with pytest.raises(schedule.NoSessionAvailable) as raised:
        schedule.next_session_type(conn, DAY)
    assert "no session type is available" in str(raised.value)
    assert raised.value.reasons == {
        name: detail[name]["reason"] for name in schedule.SESSION_TYPES
    }


def test_minimum_session_omits_the_blocked_support_slot(conn):
    prescription = build_prescription(
        conn, for_date=DAY, session_type="squat",
        minimum_session=True, minimum_target_minutes=45, minimum_include_main=True,
    )
    note = prescription.notes["minimum_session"]
    assert note["injury_modified"] is True
    assert "bench_support" in {item["slot"] for item in note["omitted_slots"]}
    assert "horizontal_push" in note["omitted_required_patterns"]
    exercised = {item.exercise_id for item in prescription.items}
    assert "ssb_squat" in exercised
    assert not exercised & {
        "bench_press_narrow", "bench_press_pause", "dumbbell_row",
    }


def test_full_session_still_fails_without_the_explicit_opt_in(conn):
    with pytest.raises(resolver.ResolverBuildError):
        build_prescription(conn, for_date=DAY, session_type="squat")


def test_worker_maps_the_failure_to_a_named_code():
    exc = schedule.NoSessionAvailable(DAY, {"squat": "slot 'bench_support'"})
    code, message = ios_plan_worker._build_failure(exc)
    assert code == "no_session_available"
    assert "no session type is available" in message


def test_resolver_preview_returns_409_with_reasons(tmp_path):
    path = tmp_path / "coach.db"
    store = db.Store(path)
    _seed(store.connection)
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

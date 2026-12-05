"""A no-session plan request keeps its reasons through the worker, the row and the API.

The async iOS path is the one that matters: the worker builds off-thread, writes a failure row,
and the phone polls the row later. The code and message alone used to be all that survived, so
the recovery UI could never explain why no workout was available.
"""

from __future__ import annotations

import datetime
import json
import threading
import urllib.request
import uuid

from conftest import make_readiness, make_training

from strength_coach import settings_profile
from strength_coach.prescribe import schedule
from strength_coach.store import db, importer, ios_devices, ios_workflow, repositories
from strength_coach.web import ios_plan_worker
from strength_coach.web.server import create_server

TODAY = datetime.date.today().isoformat()
BLOCKED = (
    "squat", "hinge", "horizontal_push", "horizontal_pull",
    "vertical_push", "vertical_pull",
)


def _seed(path):
    rows = [
        {"Date": TODAY, "Exercise": "Competition Squat", "Weight_Used": "140",
         "RIR": "2", "Reps_Done": "3"},
        {"Date": TODAY, "Exercise": "Competition Bench Press", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"},
    ]
    training = make_training(rows)
    readiness = make_readiness([{"Date": TODAY}])
    store = db.Store(path)
    try:
        importer.import_export(
            store.connection, training, readiness,
            training_sha256=importer.sha256_frame(training),
            readiness_sha256=importer.sha256_frame(readiness),
        )
        repositories.append_athlete_profile(
            store.connection, effective_from=TODAY, sessions_per_week_target=3
        )
        settings_profile.save(
            store.connection, set_values={"resolver.enabled": True},
            resolver_enable_confirmed=True, effective_from=TODAY,
        )
        # Every main lift is blocked, so the scheduler cannot offer any family.
        repositories.append_athlete_constraint(
            store.connection, kind="contraindication", region="shoulder",
            severity="hard_exclude", forbidden_patterns=list(BLOCKED), since=TODAY,
        )
        code = ios_devices.mint_pairing_code(store.connection)["code"]
        device = ios_devices.pair(store.connection, code=code, label="Test iPhone")
        now = ios_workflow.now()
        ios_workflow.enqueue_plan_request(
            store.connection,
            issued_plan_id=uuid.uuid4().hex,
            execution_id=str(uuid.uuid4()),
            device_id=device["device"]["device_id"],
            pairing_device_id=device["device"]["device_id"],
            for_date=TODAY,
            requested_session_type="auto",
            settings={"session_type": "auto"},
            build_inputs={},
            readiness_json="{}",
            readiness_ack=True,
            created_at=ios_workflow.iso(now),
            request_expires_at=ios_workflow.iso(now + datetime.timedelta(hours=1)),
        )
    finally:
        store.close()
    return device


def _get(base, path, token):
    request = urllib.request.Request(
        base + path, headers={"Authorization": f"Bearer {token}"}, method="GET",
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"))


def test_worker_persists_and_api_returns_no_session_reasons(tmp_path):
    path = tmp_path / "coach.db"
    device = _seed(path)

    assert ios_plan_worker.drain_once(path, threading.Semaphore(1)) is True

    with db.Store(path) as store:
        row = store.connection.execute(
            "SELECT status, error_code, error_details_json FROM ios_issued_plan"
        ).fetchone()
    assert row["status"] == "error"
    assert row["error_code"] == "no_session_available"
    persisted = json.loads(row["error_details_json"])
    assert set(persisted["reasons"]) == set(schedule.SESSION_TYPES)
    assert persisted["suggestions"] == list(schedule.NO_SESSION_SUGGESTIONS)

    httpd = create_server(path, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        token = device["token"]
        plan = _get(base, "/api/ios/v1/plans/current", token)
        assert plan["status"] == "error"
        assert plan["error"]["code"] == "no_session_available"
        assert set(plan["error"]["reasons"]) == set(schedule.SESSION_TYPES)
        assert plan["error"]["suggestions"] == list(schedule.NO_SESSION_SUGGESTIONS)

        today = _get(base, "/api/ios/v1/today", token)
        assert today["plan"]["error"]["code"] == "no_session_available"
        assert set(today["plan"]["error"]["reasons"]) == set(schedule.SESSION_TYPES)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)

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

from conftest import make_training, serving
from test_rust_prescriber import RUST_CLI, requires_cli

from strength_coach import settings_profile
from strength_coach.store import db, importer, ios_devices, ios_workflow, repositories
from strength_coach.web import ios_plan_worker
from strength_coach.web.server import create_server

pytestmark = requires_cli

BLOCKED = (
    "squat", "hinge", "horizontal_push", "horizontal_pull",
    "vertical_push", "vertical_pull",
)


def _seed(path, *, max_session_minutes=60):
    # Read now, not at import: the worker refuses a request from an earlier server date,
    # and a run that starts before midnight reaches this test after it.
    today = datetime.date.today().isoformat()
    rows = [
        {"Date": today, "Exercise": "Competition Squat", "Weight_Used": "140",
         "RIR": "2", "Reps_Done": "3"},
        {"Date": today, "Exercise": "Competition Bench Press", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"},
    ]
    training = make_training(rows)
    store = db.Store(path)
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        repositories.append_athlete_profile(
            store.connection, effective_from=today, sessions_per_week_target=3,
            max_session_minutes=max_session_minutes
        )
        settings_profile.save(
            store.connection,
            set_values={
                "resolver.enabled": True,
                "rust_resolver.enabled": True,
                "rust_resolver.cli_path": str(RUST_CLI),
            },
            resolver_enable_confirmed=True, effective_from=today,
        )
        # Every main lift is blocked, so the scheduler cannot offer any family.
        repositories.append_athlete_constraint(
            store.connection, kind="contraindication", region="shoulder",
            severity="hard_exclude", forbidden_patterns=list(BLOCKED), since=today,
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
            for_date=today,
            requested_session_type="auto",
            settings={"session_type": "auto"},
            build_inputs={},
            readiness_json="{}",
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


def test_worker_builds_an_accessory_fallback_when_no_session_is_available(tmp_path):
    path = tmp_path / "coach.db"
    device = _seed(path)

    assert ios_plan_worker.drain_once(path, threading.Semaphore(1)) is True

    with db.Store(path) as store:
        row = store.connection.execute(
            "SELECT status, session_type, plan_json, load_catalogue_json "
            "FROM ios_issued_plan"
        ).fetchone()
    assert row["status"] == "ready"
    assert row["session_type"] == "accessory"
    # The phone needs the table to show loads for an offline swap or addition.
    assert json.loads(row["load_catalogue_json"])["exercises"]
    plan = json.loads(row["plan_json"])
    assert plan["session_type"] == "accessory"
    assert plan["notes"]["injury_modified"]["fallback"] == "accessory_only"

    httpd = create_server(path, "127.0.0.1", 0)
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    with serving(httpd):
        token = device["token"]
        current = _get(base, "/api/ios/v1/plans/current", token)
        assert current["status"] == "ready"

        today = _get(base, "/api/ios/v1/today", token)
        assert today["plan"]["status"] == "ready"


def test_worker_caps_accessory_fallback_target_by_profile_maximum(tmp_path):
    path = tmp_path / "coach.db"
    _seed(path, max_session_minutes=20)

    assert ios_plan_worker.drain_once(path, threading.Semaphore(1)) is True

    with db.Store(path) as store:
        row = store.connection.execute(
            "SELECT status, plan_json FROM ios_issued_plan"
        ).fetchone()
    assert row["status"] == "ready"
    plan = json.loads(row["plan_json"])
    assert plan["notes"]["injury_modified"]["target_minutes"] == 20

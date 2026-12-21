"""Phase 2 iOS online strength workflow contract tests.

The live threaded server and a temporary SQLite database are used throughout. No test touches the
owner's live data/coach.db.
"""

from __future__ import annotations

import concurrent.futures
import contextlib
import datetime
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

import pytest
from conftest import make_training

from strength_coach import ios_config
from strength_coach.features.deload import DeloadDecision
from strength_coach.store import db, importer, ios_devices, ios_workflow, queries
from strength_coach.utils import exercises, paths
from strength_coach.web import ios_plan_worker, plan_requests
from strength_coach.web import server as web_server
from strength_coach.web.server import create_server


@pytest.fixture
def ios(tmp_path):
    path = tmp_path / "coach.db"
    today = datetime.date.today().isoformat()
    yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    rows = [
        {"Date": today, "Exercise": "Competition Squat", "Weight_Used": "140",
         "RIR": "2", "Reps_Done": "3"},
        {"Date": today, "Exercise": "Competition Bench Press", "Weight_Used": "100",
         "RIR": "2", "Reps_Done": "5"},
        {"Date": yesterday, "Exercise": "Competition Deadlift", "Weight_Used": "180",
         "RIR": "2", "Reps_Done": "3"},
    ]
    training = make_training(rows)
    store = db.Store(path)
    importer.import_export(
        store.connection, training,
        training_sha256=importer.sha256_frame(training),
    )
    store.close()

    httpd = create_server(path, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "base": f"http://127.0.0.1:{httpd.server_address[1]}",
            "path": path,
            "today": today,
            "server": httpd,
        }
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        # The dispatcher is a per-process singleton; stop it so the next test's temporary
        # database does not inherit a worker watching a deleted file.
        ios_plan_worker.stop_dispatcher()
        # A build that outlives the dispatcher join keeps the process-global CPU slot. Wait
        # for it, or the next test in this worker can time out in `_hold_cpu_slot`.
        _wait_for_cpu_slot_idle()


def _request_full(base, path, *, method="GET", payload=None, token=None,
                  key=None, headers=None):
    merged = dict(headers or {})
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        merged["Content-Type"] = "application/json"
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    if key is not None:
        merged["Idempotency-Key"] = key
    request = urllib.request.Request(
        base + path, data=data, headers=merged, method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            raw = response.read().decode("utf-8")
            return response.status, json.loads(raw), dict(response.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            body = json.loads(raw)
        except ValueError:
            body = {"raw": raw}
        return exc.code, body, dict(exc.headers)


def _request(base, path, **kwargs):
    status, body, _ = _request_full(base, path, **kwargs)
    return status, body


def _mint(path):
    store = db.Store(path)
    try:
        return ios_devices.mint_pairing_code(store.connection)["code"]
    finally:
        store.close()


def _pair(base, code, label="iPhone"):
    return _request(base, "/api/ios/v1/pair", method="POST",
                    payload={"code": code, "label": label})


def _paired(ios):
    code = _mint(ios["path"])
    status, body = _pair(ios["base"], code)
    assert status == 200, body
    return body["token"], body["device"]


def _scalar(path, sql, params=()):
    store = db.Store(path)
    try:
        row = store.connection.execute(sql, params).fetchone()
        return row[0] if row is not None else None
    finally:
        store.close()


def _row(path, sql, params=()):
    store = db.Store(path)
    try:
        row = store.connection.execute(sql, params).fetchone()
        return dict(row) if row is not None else None
    finally:
        store.close()


def _plan_state(ios, token):
    status, body = _request(ios["base"], "/api/ios/v1/plans/current", token=token)
    assert status == 200, body
    return body


def _wait_for_plan(ios, token, *, timeout=60.0):
    """Poll until the request settles; the dispatcher may already have built it."""
    deadline = time.monotonic() + timeout
    while True:
        state = _plan_state(ios, token)
        if state["status"] in {"ready", "error", "none"}:
            return state
        if time.monotonic() >= deadline:
            raise AssertionError(f"plan request did not settle: {state}")
        time.sleep(0.05)


def _issue(ios, token, *, key=None, body=None, wait=True):
    """POST the request, then return the settled state.

    R7 made issue asynchronous, so the common case for a test is "the plan is ready": the
    return value keeps the old (status, payload) shape with the READY payload. Pass
    wait=False to inspect the 202 body itself.
    """
    status, issued = _request(
        ios["base"], "/api/ios/v1/prescriptions", method="POST",
        payload=body if body is not None else {}, token=token,
        key=key or uuid.uuid4().hex,
    )
    if not wait or status != 202:
        return status, issued
    state = _wait_for_plan(ios, token)
    return 200, state


def _start(ios, token, issued_plan_id, *, key=None, body=None):
    payload = body if body is not None else {"issued_plan_id": issued_plan_id}
    return _request(
        ios["base"], "/api/ios/v1/workouts", method="POST",
        payload=payload, token=token, key=key or uuid.uuid4().hex,
    )


def _first_item(plan):
    items = plan.get("items") or []
    assert items, "the issued plan is empty"
    return items[0]


def _add_set(ios, token, workout_id, item, *, key=None, **overrides):
    payload = {
        "exercise_id": item["exercise_id"],
        "load_kg": item.get("load_kg"),
        "reps": 3,
        "rir": 2,
        "velocity_mps": 0.62,
        "set_index": 1,
    }
    payload.update(overrides)
    return _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/sets", method="POST",
        payload=payload, token=token, key=key or uuid.uuid4().hex,
    )


def _plan_edit(ios, token, workout_id, suffix, payload, *, key=None):
    return _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/plan{suffix}", method="POST",
        payload=payload, token=token, key=key or uuid.uuid4().hex,
    )


def _active_workout(ios, token):
    status, today = _request(ios["base"], "/api/ios/v1/today", token=token)
    assert status == 200, today
    return today.get("active_workout")


# --- prescription issue ----------------------------------------------------


def test_prescription_issue_queues_then_publishes_a_preview(ios):
    token, _ = _paired(ios)
    status, queued = _issue(ios, token, wait=False)
    assert status == 202, queued
    assert queued["status"] == "queued"
    assert queued["issued_plan_id"]
    assert queued["request_expires_at"]
    assert queued["plan_expires_at"] is None
    assert "plan" not in queued

    body = _wait_for_plan(ios, token)
    assert body["status"] == "ready", body
    assert body["issued_plan_id"] == queued["issued_plan_id"]
    assert body["for_date"] == ios["today"]
    assert body["plan"]["items"]
    assert body["plan"]["for_date"] == ios["today"]
    assert body["plan_expires_at"]
    plan_row = _row(
        ios["path"],
        "SELECT * FROM ios_issued_plan WHERE issued_plan_id = ?",
        (body["issued_plan_id"],),
    )
    assert plan_row["status"] == "ready"
    # R7: a preview is not a prescription. The rows appear when the owner starts it.
    assert plan_row["prescription_id"] is None
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM prescription")) == 0

    status, rejected = _request(
        ios["base"], "/api/ios/v1/prescriptions", method="POST",
        payload={"plan": {"items": []}}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 400
    assert "plan" in rejected["fields"]
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM ios_issued_plan")) == 1


def test_prescription_issue_rejects_the_retired_ack(ios):
    token, _ = _paired(ios)
    store = db.Store(ios["path"])
    try:
        store.connection.execute(
            "DELETE FROM readiness_day WHERE on_date = ?", (ios["today"],)
        )
        store.connection.execute(
            "DELETE FROM readiness_entry WHERE on_date = ?", (ios["today"],)
        )
    finally:
        store.close()

    # Readiness no longer gates a plan request. The retired acknowledgement is removed from
    # the contract, so a client that still sends it is rejected like any unknown field.
    status, body = _issue(ios, token)
    assert status == 200, body
    status, body = _issue(ios, token, body={"readiness_ack": True})
    assert status == 400, body
    assert body["code"] == "unknown_field"
    assert "readiness_ack" in body["fields"]


def test_prescription_supersedes_previous_live_plan(ios):
    token, _ = _paired(ios)
    status, first = _issue(ios, token)
    assert status == 200, first
    status, second = _issue(ios, token)
    assert status == 200, second
    first_row = _row(
        ios["path"],
        "SELECT superseded_at FROM ios_issued_plan WHERE issued_plan_id = ?",
        (first["issued_plan_id"],),
    )
    assert first_row["superseded_at"] is not None
    status, body = _start(ios, token, first["issued_plan_id"])
    assert status == 410, body
    assert body["code"] == "plan_superseded"


def test_prescription_issue_requires_idempotency_and_rejects_unknown_fields(ios):
    token, _ = _paired(ios)
    status, body = _request(
        ios["base"], "/api/ios/v1/prescriptions", method="POST",
        payload={}, token=token,
    )
    assert status == 400, body
    assert body["code"] == "idempotency_key_required"

    status, body = _issue(ios, token, body={"session_type": "squat"})
    assert status == 400, body
    assert "session_type" in body["fields"]

    # The retired readiness acknowledgement is no longer part of the request at all.
    status, body = _issue(ios, token, body={"readiness_ack": "yes"})
    assert status == 400, body
    assert body["code"] == "unknown_field"
    assert body["fields"]["readiness_ack"] == "not accepted"


def test_scheduled_deload_defer_is_persisted_and_frozen_into_the_issued_plan(
    ios, monkeypatch,
):
    token, _ = _paired(ios)
    event = DeloadDecision(
        reason="test scheduled deload",
        trigger="scheduled",
        block_week=6,
        event_id="scheduled:2026-01-01:2026-02-05",
        schedule_anchor="2026-01-01",
        window_starts_on="2026-02-05",
        window_ends_on="2026-02-11",
    )
    def scheduled_decision(conn, *args, **kwargs):
        stored = queries.latest_scheduled_deload_decision(conn, event.event_id)
        return DeloadDecision(
            reason=event.reason,
            trigger=event.trigger,
            block_week=event.block_week,
            event_id=event.event_id,
            schedule_anchor=event.schedule_anchor,
            window_starts_on=event.window_starts_on,
            window_ends_on=event.window_ends_on,
            owner_decision=stored["decision"] if stored else None,
            owner_decision_id=(
                int(stored["decision_id"]) if stored else None
            ),
        )
    monkeypatch.setattr(
        web_server.deload_feature,
        "scheduled_decision",
        scheduled_decision,
    )
    status, body = _issue(ios, token)
    assert status == 409, body
    assert body["code"] == "confirmation_required"
    assert "scheduled_deload" in body["details"]
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM ios_issued_plan")) == 0

    decision_body = {
        "scheduled_deload_decision": {
            "event_id": event.event_id,
            "decision": "defer",
            "expected_decision_id": None,
        },
    }
    key = uuid.uuid4().hex
    status, body = _issue(ios, token, key=key, body=decision_body)
    assert status == 200, body
    assert "deload" not in body["plan"]["notes"]
    stored = _row(
        ios["path"],
        "SELECT decision_id, decision, consumed_by_issuance_id, "
        "reconsider_after_issuance_id "
        "FROM scheduled_deload_decision",
    )
    assert stored["decision"] == "deferred"
    assert stored["consumed_by_issuance_id"] == body["issued_plan_id"]
    assert stored["reconsider_after_issuance_id"] == body["issued_plan_id"]
    build_inputs = json.loads(_row(
        ios["path"],
        "SELECT build_inputs_json FROM ios_issued_plan WHERE issued_plan_id = ?",
        (body["issued_plan_id"],),
    )["build_inputs_json"])
    assert build_inputs["scheduled_deload"]["owner_decision"] == "deferred"

    status, body = _issue(ios, token)
    assert status == 409, body
    assert body["details"]["scheduled_deload"]["decision_id"] == stored["decision_id"]

    decision_body["scheduled_deload_decision"]["decision"] = "accept"
    decision_body["scheduled_deload_decision"]["expected_decision_id"] = (
        stored["decision_id"]
    )
    status, accepted = _issue(
        ios, token, key=uuid.uuid4().hex, body=decision_body
    )
    assert status == 200, accepted
    assert accepted["plan"]["notes"]["deload"]["trigger"] == "scheduled"
    accepted_inputs = json.loads(_row(
        ios["path"],
        "SELECT build_inputs_json FROM ios_issued_plan WHERE issued_plan_id = ?",
        (accepted["issued_plan_id"],),
    )["build_inputs_json"])
    assert accepted_inputs["scheduled_deload"]["owner_decision"] == "accepted"


def test_reactive_deload_no_longer_hides_the_scheduled_question(ios, monkeypatch):
    token, _ = _paired(ios)
    scheduled = DeloadDecision(
        reason="test scheduled deload",
        trigger="scheduled",
        block_week=6,
        event_id="scheduled:2026-01-01:2026-02-05",
        schedule_anchor="2026-01-01",
        window_starts_on="2026-02-05",
        window_ends_on="2026-02-11",
    )
    reactive = DeloadDecision(
        reason="local reactive deload -- Core",
        trigger="reactive_local",
        block_week=6,
        scope="local",
        regions=("core",),
        exercise_ids=("ab_wheel",),
    )
    def scheduled_decision(conn, *args, **kwargs):
        stored = queries.latest_scheduled_deload_decision(conn, scheduled.event_id)
        return DeloadDecision(
            reason=scheduled.reason,
            trigger=scheduled.trigger,
            block_week=scheduled.block_week,
            event_id=scheduled.event_id,
            schedule_anchor=scheduled.schedule_anchor,
            window_starts_on=scheduled.window_starts_on,
            window_ends_on=scheduled.window_ends_on,
            owner_decision=stored["decision"] if stored else None,
            owner_decision_id=(
                int(stored["decision_id"]) if stored else None
            ),
        )
    monkeypatch.setattr(
        web_server.deload_feature,
        "scheduled_decision",
        scheduled_decision,
    )
    monkeypatch.setattr(
        web_server.deload_feature,
        "reactive_decision",
        lambda *args, **kwargs: reactive,
    )

    # The local deload is narrower, not stricter, so the question is still asked.
    status, body = _issue(ios, token)
    assert status == 409, body
    assert body["code"] == "confirmation_required"
    assert "scheduled_deload" in body["details"]
    assert "already reducing" in body["details"]["scheduled_deload"]["reason"]

    # Accepting applies the full-scope scheduled decision, not the local one.
    status, accepted = _issue(ios, token, key=uuid.uuid4().hex, body={
        "scheduled_deload_decision": {
            "event_id": scheduled.event_id,
            "decision": "accept",
            "expected_decision_id": None,
        },
    })
    assert status == 200, accepted
    assert accepted["plan"]["notes"]["deload"]["trigger"] == "scheduled"


def test_drop_confirmation_is_independent_of_deload_confirmation(ios, monkeypatch):
    token, _ = _paired(ios)
    monkeypatch.setattr(
        web_server.deload_feature,
        "scheduled_decision",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        plan_requests,
        "drop_confirmation_window",
        lambda conn, day: {
            "date": day, "applies": True, "reason": "test drop window",
        },
    )
    status, body = _issue(ios, token)
    assert status == 409, body
    assert "drop" in body["details"]
    status, body = _issue(ios, token, body={"confirmations": {"drop": False}})
    assert status == 200, body


# --- start -----------------------------------------------------------------


def test_start_by_id_is_idempotent_and_adopts_active_workout(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    key = uuid.uuid4().hex
    status, first = _start(ios, token, issued["issued_plan_id"], key=key)
    assert status == 200, first
    assert first["status"] == "in_progress"
    # R7: the start transaction is what writes the prescription, and the workout links to it.
    started_row = _row(
        ios["path"],
        "SELECT prescription_id FROM workout_session WHERE workout_id = ?",
        (first["workout_id"],),
    )
    assert started_row["prescription_id"]
    assert first["prescription_id"] == started_row["prescription_id"]
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 1

    status, replay, headers = _request_full(
        ios["base"], "/api/ios/v1/workouts", method="POST",
        payload={"issued_plan_id": issued["issued_plan_id"]},
        token=token, key=key,
    )
    assert status == 200, replay
    assert replay["workout_id"] == first["workout_id"]
    assert headers.get("Idempotent-Replay") == "true"
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 1

    status, adopted = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, adopted
    assert adopted["workout_id"] == first["workout_id"]
    row = _row(
        ios["path"],
        "SELECT consumed_at, workout_id FROM ios_issued_plan WHERE issued_plan_id = ?",
        (issued["issued_plan_id"],),
    )
    assert row["consumed_at"] is not None
    assert row["workout_id"] == first["workout_id"]


def test_start_rejects_another_pairing_and_client_plan_content(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    code = _mint(ios["path"])
    status, second = _pair(ios["base"], code, label="Other iPhone")
    assert status == 200, second

    # Another phone is another pairing; the plan is not visible to it.
    status, body = _start(ios, second["token"], issued["issued_plan_id"])
    assert status == 404, body
    assert body["code"] == "plan_not_found"

    status, body = _start(
        ios, token, issued["issued_plan_id"],
        body={"issued_plan_id": issued["issued_plan_id"], "plan": {"items": []}},
    )
    assert status == 400, body
    assert "plan" in body["fields"]


def test_start_rejects_expired_and_consumed_plans(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    store = db.Store(ios["path"])
    try:
        store.connection.execute(
            "UPDATE ios_issued_plan SET plan_expires_at = ? WHERE issued_plan_id = ?",
            ("2000-01-01T00:00:00+00:00", issued["issued_plan_id"]),
        )
    finally:
        store.close()
    status, body = _start(ios, token, issued["issued_plan_id"])
    assert status == 410, body
    assert body["code"] == "plan_expired"

    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, started = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, started
    status, completed = _request(
        ios["base"], f"/api/ios/v1/workouts/{started['workout_id']}/complete",
        method="POST", payload={"not_recorded": True}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, completed
    status, body = _start(ios, token, issued["issued_plan_id"])
    assert status == 410, body
    assert body["code"] == "plan_consumed"


# --- sets, form, completion, abandon --------------------------------------


def test_add_set_stores_manual_velocity_and_retries_without_duplicates(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])

    key = uuid.uuid4().hex
    status, first = _add_set(ios, token, workout["workout_id"], item, key=key)
    assert status == 200, first
    assert len(first["sets"]) == 1
    assert first["sets"][0]["velocity"] == 0.62

    status, replay, headers = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/sets",
        method="POST",
        payload={
            "exercise_id": item["exercise_id"], "load_kg": item.get("load_kg"),
            "reps": 3, "rir": 2, "velocity_mps": 0.62, "set_index": 1,
        },
        token=token, key=key,
    )
    assert status == 200, replay
    assert len(replay["sets"]) == 1
    assert headers.get("Idempotent-Replay") == "true"

    status, deduped = _add_set(
        ios, token, workout["workout_id"], item, set_index=1
    )
    assert status == 200, deduped
    assert len(deduped["sets"]) == 1

    status, second = _add_set(
        ios, token, workout["workout_id"], item, set_index=2
    )
    assert status == 200, second
    assert len(second["sets"]) == 2

    status, invalid = _add_set(
        ios, token, workout["workout_id"], item,
        set_index=3, velocity_mps=0,
    )
    assert status == 400, invalid
    assert "velocity_mps" in invalid["fields"]

    status, invalid = _add_set(
        ios, token, workout["workout_id"], item, set_index=4, rir=7
    )
    assert status == 400, invalid
    assert "rir" in invalid["fields"]


def test_set_index_conflict_uses_a_structured_error_code(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])
    status, first = _add_set(ios, token, workout["workout_id"], item, set_index=1)
    assert status == 200, first

    # The same exercise/index with a different payload is the real set-identity conflict.
    status, conflict = _add_set(
        ios, token, workout["workout_id"], item, set_index=1, load_kg=999.0
    )

    assert status == 400, conflict
    assert conflict["code"] == "set_index_conflict"
    assert conflict["error"].startswith("set_index_conflict:")


def test_ios_remove_performed_set(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])
    status, added = _add_set(ios, token, workout["workout_id"], item)
    assert status == 200, added
    set_id = added["sets"][-1]["set_id"]

    key = uuid.uuid4().hex
    status, removed = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/remove-set",
        method="POST", payload={"set_id": set_id}, token=token, key=key,
    )
    assert status == 200, removed
    assert all(row["set_id"] != set_id for row in removed["sets"])

    status, replay, headers = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/remove-set",
        method="POST", payload={"set_id": set_id}, token=token, key=key,
    )
    assert status == 200, replay
    assert headers.get("Idempotent-Replay") == "true"


def test_form_and_complete_materialise_once(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])
    assert _add_set(ios, token, workout["workout_id"], item)[0] == 200

    status, formed = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/form",
        method="POST", payload={"exercise_id": item["exercise_id"], "rating": 4},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, formed
    assert formed["forms"][0]["rating"] == 4

    status, invalid = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/complete",
        method="POST", payload={}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 400, invalid
    assert invalid["code"] == "session_rpe_required"

    status, invalid_productivity = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/complete",
        method="POST", payload={"session_rpe": 7, "productivity": 6},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 400, invalid_productivity
    assert invalid_productivity["fields"]["productivity"] == "must be an integer from 1 to 5"

    key = uuid.uuid4().hex
    payload = {
        "session_rpe": 7, "duration_min": 45, "notes": "test session",
        "productivity": 4,
    }
    status, completed = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/complete",
        method="POST", payload=payload, token=token, key=key,
    )
    assert status == 200, completed
    assert completed["status"] == "completed"
    assert completed["session_rpe"] == 7.0
    assert _scalar(
        ios["path"], "SELECT productivity FROM session_feedback WHERE session_id = ?",
        (workout["workout_id"],),
    ) == 4
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM session WHERE session_id = ?",
        (workout["workout_id"],),
    )) == 1

    status, replay, headers = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/complete",
        method="POST", payload=payload, token=token, key=key,
    )
    assert status == 200, replay
    assert headers.get("Idempotent-Replay") == "true"
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM session WHERE session_id = ?",
        (workout["workout_id"],),
    )) == 1

    status, body = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/complete",
        method="POST", payload={"not_recorded": True}, token=token,
        key=uuid.uuid4().hex,
    )
    # A later same-pairing finish of an already-completed session is accepted as an
    # idempotent completion: it adds no materialisation and does not overwrite recorded RPE.
    assert status == 200, body
    assert body["status"] == "completed"
    assert body["session_rpe"] == 7.0
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_event WHERE workout_id = ? AND event_type = 'end'",
        (workout["workout_id"],),
    )) == 1

    status, history = _request(ios["base"], "/api/ios/v1/history", token=token)
    assert status == 200
    assert any(s["session_id"] == workout["workout_id"] for s in history["sessions"])


def test_a_later_same_pairing_finish_opens_the_window_and_fills_missing_feedback(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    workout_id = workout["workout_id"]

    status, first = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete",
        method="POST", payload={"session_rpe": 6, "duration_min": 30},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, first
    assert first["session_rpe"] == 6.0

    # A phone-held finish arrives after the first completion: it opens the reconciliation
    # window for the watch's pending work and fills only the feedback still blank.
    status, second = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete",
        method="POST", payload={
            "session_rpe": 8, "duration_min": 40, "notes": "phone finish",
            "productivity": 5, "pending_devices": ["watch-1"],
        },
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, second
    assert second["session_rpe"] == 6.0
    status, summary = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/summary", token=token,
    )
    assert status == 200, summary
    assert summary["summary"]["reconciliation"]["state"] == "open"
    assert summary["summary"]["reconciliation"]["pending_devices"] == ["watch-1"]
    assert _scalar(
        ios["path"], "SELECT notes FROM workout_session WHERE workout_id = ?",
        (workout_id,),
    ) == "phone finish"
    assert _scalar(
        ios["path"],
        "SELECT productivity FROM session_feedback WHERE session_id = ? "
        "ORDER BY rowid DESC LIMIT 1",
        (workout_id,),
    ) == 5
    assert _scalar(
        ios["path"],
        "SELECT COUNT(*) FROM session_feedback WHERE session_id = ? AND srpe IS NOT NULL",
        (workout_id,),
    ) == 1
    assert _scalar(
        ios["path"],
        "SELECT srpe FROM session_feedback WHERE session_id = ? "
        "AND srpe IS NOT NULL",
        (workout_id,),
    ) == 6.0
    assert _scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_event WHERE workout_id = ? AND event_type = 'end'",
        (workout_id,),
    ) == 1
    assert _scalar(
        ios["path"], "SELECT COUNT(*) FROM session WHERE session_id = ?",
        (workout_id,),
    ) == 1


def test_a_stale_plan_index_is_kept_as_extra_work_and_signalled(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])

    status, added = _add_set(
        ios, token, workout["workout_id"], item, plan_item_index=999,
    )
    assert status == 200, added
    assert added["attribution_dropped"] == {
        "exercise_id": item["exercise_id"], "plan_item_index": 999, "set_index": 1,
    }
    assert added["sets"][0]["plan_item_index"] is None

    status, matched = _add_set(
        ios, token, workout["workout_id"], item,
        set_index=2, plan_item_index=item.get("order_index") or 0,
    )
    assert status == 200, matched
    assert "attribution_dropped" not in matched
    assert any(
        row["set_index"] == 2 and row["plan_item_index"] is not None
        for row in matched["sets"]
    )


def test_an_expired_receipt_falls_back_to_domain_idempotency(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])
    workout_id = workout["workout_id"]
    key = uuid.uuid4().hex
    payload = {
        "exercise_id": item["exercise_id"], "load_kg": item.get("load_kg"),
        "reps": 3, "rir": 2, "velocity_mps": 0.62, "set_index": 1,
    }

    status, first = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/sets", method="POST",
        payload=payload, token=token, key=key,
    )
    assert status == 200, first
    store = db.Store(ios["path"])
    try:
        store.connection.execute(
            "UPDATE ios_operation_receipt SET expires_at = ?",
            ("2000-01-01T00:00:00+00:00",),
        )
        store.connection.commit()
    finally:
        store.close()
    status, replayed, headers = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/sets", method="POST",
        payload=payload, token=token, key=key,
    )
    assert status == 200, replayed
    assert headers.get("Idempotent-Replay") is None
    assert _scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (workout_id,),
    ) == 1


# --- concurrency, lost responses, recovery -------------------------------


def _concurrent_require_barrier(monkeypatch):
    """Release both requests from config loading at the same instant.

    The receipt check moved inside the write transaction, so the second request must wait
    there. In the old code both requests would reach their pre-transaction receipt lookup and
    both see no receipt.
    """
    barrier = threading.Barrier(2)
    original = web_server.Handler._ios_require_mutations

    def synchronized(self):
        config = original(self)
        with contextlib.suppress(threading.BrokenBarrierError):
            barrier.wait(timeout=2)
        return config

    monkeypatch.setattr(web_server.Handler, "_ios_require_mutations", synchronized)

    # The old code looked up the receipt before opening the write transaction. Pausing both
    # lookups makes that race deterministic: the fixed code holds one transaction, so only
    # one lookup can enter and the other times out while waiting for the write lock.
    receipt_barrier = threading.Barrier(2)
    original_get = web_server.ios_workflow.get_receipt

    def get_receipt(conn, device_id, operation_id):
        result = original_get(conn, device_id, operation_id)
        with contextlib.suppress(threading.BrokenBarrierError):
            receipt_barrier.wait(timeout=0.5)
        return result

    monkeypatch.setattr(web_server.ios_workflow, "get_receipt", get_receipt)
    return barrier


def test_lost_start_response_retry_replays_one_workout(ios):
    token, _ = _paired(ios)
    key = uuid.uuid4().hex
    status, issued = _issue(ios, token)
    assert status == 200, issued
    payload = {"issued_plan_id": issued["issued_plan_id"]}
    first = _request_full(
        ios["base"], "/api/ios/v1/workouts", method="POST",
        payload=payload, token=token, key=key,
    )
    second = _request_full(
        ios["base"], "/api/ios/v1/workouts", method="POST",
        payload=payload, token=token, key=key,
    )
    assert first[0] == 200 and second[0] == 200, (first, second)
    assert second[2].get("Idempotent-Replay") == "true"
    assert first[1]["workout_id"] == second[1]["workout_id"]
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 1
    row = _row(
        ios["path"],
        "SELECT consumed_at, workout_id FROM ios_issued_plan WHERE issued_plan_id = ?",
        (payload["issued_plan_id"],),
    )
    assert row["consumed_at"] is not None
    assert row["workout_id"] == first[1]["workout_id"]


def test_lost_set_response_retry_replays_without_duplicate(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])
    key = uuid.uuid4().hex
    payload = {
        "exercise_id": item["exercise_id"],
        "load_kg": item.get("load_kg"),
        "reps": 3, "rir": 2, "velocity_mps": 0.62, "set_index": 1,
    }
    first = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/sets",
        method="POST", payload=payload, token=token, key=key,
    )
    second = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/sets",
        method="POST", payload=payload, token=token, key=key,
    )
    assert first[0] == 200 and second[0] == 200, (first, second)
    assert second[2].get("Idempotent-Replay") == "true"
    assert len(first[1]["sets"]) == 1
    assert len(second[1]["sets"]) == 1
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (workout["workout_id"],),
    )) == 1


def test_lost_completion_response_retry_replays_one_session(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])
    assert _add_set(ios, token, workout["workout_id"], item)[0] == 200
    key = uuid.uuid4().hex
    payload = {"session_rpe": 7, "duration_min": 45, "notes": "lost response"}
    first = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/complete",
        method="POST", payload=payload, token=token, key=key,
    )
    second = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/complete",
        method="POST", payload=payload, token=token, key=key,
    )
    assert first[0] == 200 and second[0] == 200, (first, second)
    assert second[2].get("Idempotent-Replay") == "true"
    assert first[1]["status"] == "completed"
    assert second[1]["status"] == "completed"
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM session WHERE session_id = ?",
        (workout["workout_id"],),
    )) == 1


def test_concurrent_identical_set_requests_do_not_duplicate(ios, monkeypatch):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])
    key = uuid.uuid4().hex
    payload = {
        "exercise_id": item["exercise_id"],
        "load_kg": item.get("load_kg"),
        "reps": 3, "rir": 2, "velocity_mps": 0.62, "set_index": 1,
    }
    _concurrent_require_barrier(monkeypatch)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                _request_full,
                ios["base"],
                f"/api/ios/v1/workouts/{workout['workout_id']}/sets",
                method="POST", payload=payload, token=token, key=key,
            )
            for _ in range(2)
        ]
        results = [future.result(timeout=20) for future in futures]
    assert [status for status, _, _ in results] == [200, 200]
    assert sum(
        1 for _, _, headers in results
        if headers.get("Idempotent-Replay") == "true"
    ) == 1
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (workout["workout_id"],),
    )) == 1


def test_concurrent_identical_completion_materialises_one_session(ios, monkeypatch):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])
    assert _add_set(ios, token, workout["workout_id"], item)[0] == 200
    key = uuid.uuid4().hex
    payload = {"session_rpe": 7, "duration_min": 45}
    _concurrent_require_barrier(monkeypatch)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(
                _request_full,
                ios["base"],
                f"/api/ios/v1/workouts/{workout['workout_id']}/complete",
                method="POST", payload=payload, token=token, key=key,
            )
            for _ in range(2)
        ]
        results = [future.result(timeout=20) for future in futures]
    assert [status for status, _, _ in results] == [200, 200]
    assert sum(
        1 for _, _, headers in results
        if headers.get("Idempotent-Replay") == "true"
    ) == 1
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM session WHERE session_id = ?",
        (workout["workout_id"],),
    )) == 1


def test_active_workout_recovery_returns_logged_sets(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])
    first = _add_set(ios, token, workout["workout_id"], item)
    assert first[0] == 200, first
    status, today = _request(ios["base"], "/api/ios/v1/today", token=token)
    assert status == 200, today
    active = today["active_workout"]
    assert active["workout_id"] == workout["workout_id"]
    assert len(active["sets"]) == 1
    assert active["sets"][0]["velocity"] == 0.62

    second = _add_set(
        ios, token, workout["workout_id"], item, set_index=2
    )
    assert second[0] == 200, second
    assert len(second[1]["sets"]) == 2
    status, completed = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/complete",
        method="POST", payload={"session_rpe": 7}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, completed
    assert completed["status"] == "completed"
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (workout["workout_id"],),
    )) == 2


def test_a_different_execution_may_start_beside_an_open_session(ios):
    """WP5: identity and state decide a start, never elapsed time (D1)."""
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, first = _start(
        ios, token, issued["issued_plan_id"],
        body={"issued_plan_id": issued["issued_plan_id"],
              "execution_id": issued["execution_id"]},
    )
    assert status == 200, first

    # The same execution is idempotent: one workout, not two.
    status, again = _start(
        ios, token, issued["issued_plan_id"],
        body={"issued_plan_id": issued["issued_plan_id"],
              "execution_id": issued["execution_id"]},
    )
    assert status == 200, again
    assert again["workout_id"] == first["workout_id"]

    # A different plan is a different execution, and may exist alongside the open one.
    status, second_plan = _issue(ios, token)
    assert status == 200, second_plan
    status, second = _start(
        ios, token, second_plan["issued_plan_id"],
        body={"issued_plan_id": second_plan["issued_plan_id"],
              "execution_id": second_plan["execution_id"]},
    )
    assert status == 200, second
    assert second["workout_id"] != first["workout_id"]
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_session WHERE status = 'in_progress'",
    )) == 2


def test_lost_form_and_abandon_responses_replay(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])

    form_key = uuid.uuid4().hex
    form_payload = {"exercise_id": item["exercise_id"], "rating": 4}
    first = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/form",
        method="POST", payload=form_payload, token=token, key=form_key,
    )
    second = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/form",
        method="POST", payload=form_payload, token=token, key=form_key,
    )
    assert first[0] == 200 and second[0] == 200, (first, second)
    assert second[2].get("Idempotent-Replay") == "true"
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_form_rating WHERE workout_id = ?",
        (workout["workout_id"],),
    )) == 1

    abandon_key = uuid.uuid4().hex
    first = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/abandon",
        method="POST", payload={}, token=token, key=abandon_key,
    )
    second = _request_full(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/abandon",
        method="POST", payload={}, token=token, key=abandon_key,
    )
    assert first[0] == 200 and second[0] == 200, (first, second)
    assert second[2].get("Idempotent-Replay") == "true"
    assert first[1]["status"] == "abandoned"
    assert second[1]["status"] == "abandoned"


# --- idempotency, config flag, security ------------------------------------


def test_idempotency_conflict_for_changed_body_or_route(ios):
    token, _ = _paired(ios)
    key = uuid.uuid4().hex
    status, first = _request(
        ios["base"], "/api/ios/v1/prescriptions", method="POST",
        payload={"settings": {}}, token=token, key=key,
    )
    assert status == 202, first
    status, body = _request(
        ios["base"], "/api/ios/v1/prescriptions", method="POST",
        payload={"settings": {"session_type": "squat"}}, token=token, key=key,
    )
    assert status == 409, body
    assert body["code"] == "idempotency_conflict"

    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/readiness", method="POST",
        payload={}, token=token, key=key,
    )
    assert status == 409, body
    assert body["code"] == "idempotency_conflict"


def test_mutations_disabled_keeps_reads_available(ios, monkeypatch):
    token, _ = _paired(ios)
    monkeypatch.setattr(
        web_server.ios_config,
        "load_config",
        lambda: ios_config.IOSConfig(False, 3600, 30),
    )
    status, bootstrap = _request(
        ios["base"], "/api/ios/v1/bootstrap", token=token,
    )
    assert status == 200

# --- R7: bounded worker, eligibility and authoritative recovery -------------


@pytest.fixture
def build_spy(monkeypatch):
    """Record every build the dispatcher actually starts."""
    calls = []
    original = ios_plan_worker.build_plan

    def spy(conn, row):
        calls.append(dict(row))
        return original(conn, row)

    monkeypatch.setattr(ios_plan_worker, "build_plan", spy)
    return calls


def _plan_row(ios, issued_plan_id):
    return _row(
        ios["path"],
        "SELECT * FROM ios_issued_plan WHERE issued_plan_id = ?",
        (issued_plan_id,),
    )


def _wait_until(predicate, *, timeout=30.0, message="condition not reached"):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(message)
        time.sleep(0.02)


def _wait_for_cpu_slot_idle(timeout=60.0):
    """Wait for an abandoned plan build to release the process-global CPU slot.

    `stop_dispatcher` gives an in-flight build only a few seconds to finish. Under load--or
    beside a busy production server--a plan build can take much longer, and the retired daemon
    thread keeps the slot after its test has torn down; the next test's `_hold_cpu_slot` then
    times out. Waiting here is test-only: the slot is one semaphore shared by every dispatcher
    in the process.
    """
    slot = web_server._CPU_JOB_SLOTS
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if slot.acquire(timeout=0.05):
            slot.release()
            return
    raise AssertionError("a plan build did not release the CPU slot during teardown")


def _hold_cpu_slot():
    slot = web_server._CPU_JOB_SLOTS
    assert slot.acquire(timeout=5), "CPU slot was not free for the test"
    return slot


def test_superseded_queued_request_never_reaches_the_builder(ios, build_spy):
    token, _ = _paired(ios)
    slot = _hold_cpu_slot()
    try:
        status, first = _issue(
            ios, token, wait=False, body={"settings": {"session_type": "squat"}},
        )
        assert status == 202, first
        status, second = _issue(
            ios, token, wait=False, body={"settings": {"session_type": "hinge"}},
        )
        assert status == 202, second
    finally:
        slot.release()

    state = _wait_for_plan(ios, token)
    assert state["status"] == "ready", state
    assert state["issued_plan_id"] == second["issued_plan_id"]

    superseded = _plan_row(ios, first["issued_plan_id"])
    assert superseded["status"] == "skipped"
    assert superseded["error_code"] == "superseded"
    assert superseded["plan_json"] is None
    # Exactly one build ran: the superseded request never reached the resolver.
    assert len(build_spy) == 1
    assert build_spy[0]["issued_plan_id"] == second["issued_plan_id"]


def test_expired_queued_request_never_reaches_the_builder(ios, build_spy):
    token, _ = _paired(ios)
    slot = _hold_cpu_slot()
    try:
        status, queued = _issue(ios, token, wait=False)
        assert status == 202, queued
        store = db.Store(ios["path"])
        try:
            store.connection.execute(
                "UPDATE ios_issued_plan SET request_expires_at = ? WHERE issued_plan_id = ?",
                ("2000-01-01T00:00:00+00:00", queued["issued_plan_id"]),
            )
        finally:
            store.close()
    finally:
        slot.release()

    row = _wait_until(
        lambda: (
            _plan_row(ios, queued["issued_plan_id"])
            if _plan_row(ios, queued["issued_plan_id"])["status"] != "queued" else None
        ),
        message="the expired request was never terminalised",
    )
    assert row["status"] == "skipped"
    assert row["error_code"] == "expired"
    assert build_spy == []


def test_start_before_the_plan_is_ready_is_a_conflict(ios):
    token, _ = _paired(ios)
    slot = _hold_cpu_slot()
    try:
        status, queued = _issue(ios, token, wait=False)
        assert status == 202, queued
        status, body = _start(ios, token, queued["issued_plan_id"])
        assert status == 409, body
        assert body["code"] == "plan_not_ready"
        assert body["details"]["status"] in {"queued", "building"}
    finally:
        slot.release()

    state = _wait_for_plan(ios, token)
    assert state["status"] == "ready", state
    status, workout = _start(ios, token, state["issued_plan_id"])
    assert status == 200, workout
    assert workout["status"] == "in_progress"


def test_only_one_dispatcher_thread_is_started(ios):
    token, _ = _paired(ios)
    for _ in range(3):
        status, body = _issue(ios, token, wait=False)
        assert status == 202, body
    threads = [
        thread for thread in threading.enumerate()
        if thread.name == ios_plan_worker.DISPATCHER_NAME
    ]
    assert len(threads) == 1
    _wait_for_plan(ios, token)


def test_plans_current_is_authoritative_after_a_lost_response(ios):
    token, _ = _paired(ios)
    # The 202 is "lost": the client only has whatever the authoritative read returns.
    status, queued = _issue(ios, token, wait=False)
    assert status == 202, queued

    state = _wait_for_plan(ios, token)
    assert state["status"] == "ready"
    assert state["issued_plan_id"] == queued["issued_plan_id"]

    # A newer request replaces it; the read must never resurrect the older plan.
    status, replacement = _issue(ios, token, wait=False)
    assert status == 202, replacement
    state = _wait_for_plan(ios, token)
    assert state["issued_plan_id"] == replacement["issued_plan_id"]
    assert state["issued_plan_id"] != queued["issued_plan_id"]


def test_plans_current_reports_none_for_an_expired_ready_plan(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    store = db.Store(ios["path"])
    try:
        store.connection.execute(
            "UPDATE ios_issued_plan SET plan_expires_at = ? WHERE issued_plan_id = ?",
            ("2000-01-01T00:00:00+00:00", issued["issued_plan_id"]),
        )
    finally:
        store.close()
    state = _plan_state(ios, token)
    assert state == {"status": "none"}


def test_ios_plan_edit_routes_are_retired(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = workout["plan"]["items"][0]
    expected = {"expected_exercise_id": item["exercise_id"]}
    calls = [
        ("/items/0/swap", {"exercise_id": item["exercise_id"], **expected}),
        ("/items/0/sets", {"delta": 1, **expected}),
        ("/items/0/move", {"to_index": 0, **expected}),
        ("/items/0/remove", expected),
        ("/exercises", {"exercise_id": item["exercise_id"]}),
    ]
    for suffix, payload in calls:
        status, body = _plan_edit(
            ios, token, workout["workout_id"], suffix, payload,
        )
        assert status == 404, (suffix, body)
    # The plan is frozen: no route mutates it and the revision never moves.
    status, current = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/execution",
        token=token,
    )
    assert status == 200
    assert current["plan_revision"] == 0
    assert current["plan"] == workout["plan"]


def test_ios_execution_change_prefills_and_replays_idempotently(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    items = workout["plan"]["items"]
    first = items[0]
    other = next(
        item["exercise_id"] for item in items[1:]
        if item["exercise_id"] != first["exercise_id"]
    )
    url = f"/api/ios/v1/workouts/{workout['workout_id']}/execution"
    payload = {
        "event_id": str(uuid.uuid4()),
        "change": "substitution",
        "plan_item_index": 0,
        "exercise_id": other,
    }
    key = uuid.uuid4().hex
    status, body = _request(
        ios["base"], url, method="POST", payload=payload, token=token, key=key,
    )
    assert status == 200, body
    view = body["execution"]
    assert view["watermark"] > 0
    substitution = view["substitutions"][0]
    assert substitution["plan_item_index"] == 0
    assert substitution["exercise_id"] == other
    assert substitution["prefill_reason"] == "solved"
    assert substitution["prefill_load_kg"] > 0

    # The same operation key replays its stored receipt; the same client event id under a
    # new key is deduplicated without appending a second change.
    status, replayed = _request(
        ios["base"], url, method="POST", payload=payload, token=token, key=key,
    )
    assert status == 200, replayed
    assert replayed["execution"]["watermark"] == view["watermark"]
    status, again = _request(
        ios["base"], url, method="POST", payload=payload, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, again
    assert again["execution"]["watermark"] == view["watermark"]
    assert len(again["execution"]["substitutions"]) == 1

    # The same identity for different content is rejected, never rewritten. Use an exercise
    # that is neither the replaced item's nor an existing planned one, so the change is valid
    # on its own and only the reused event identity can fail.
    status, catalogue = _request(ios["base"], "/api/ios/v1/exercises", token=token)
    assert status == 200, catalogue
    planned = {item["exercise_id"] for item in items}
    different = next(
        entry["id"] for entry in catalogue["exercises"]
        if entry["id"] not in planned
    )
    status, conflict = _request(
        ios["base"], url, method="POST",
        payload={**payload, "exercise_id": different},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 400, conflict
    assert "already used" in conflict["error"]

    # A catalogue attempt with no value records the miss; it is never solved on arrival.
    status, body = _request(
        ios["base"], url, method="POST", token=token, key=uuid.uuid4().hex,
        payload={
            "event_id": str(uuid.uuid4()),
            "change": "addition",
            "after_item_index": 0,
            "exercise_id": other,
            "reps_low": 8,
            "reps_high": 10,
            "rir_target": 3,
            "prefill_catalogue_version": issued["load_catalogue"]["catalogue_version"],
        },
    )
    assert status == 200, body
    addition = body["execution"]["additions"][0]
    assert addition["after_item_index"] == 0
    assert addition["prefill_load_kg"] is None
    assert addition["resolved_by"] == "catalogue"
    assert addition["prefill_reason"] == "no_catalogue_prefill"
    assert body["execution"]["watermark"] > view["watermark"]

    # GET returns the same ordered view (the watch refresh path).
    status, execution = _request(ios["base"], url, token=token)
    assert status == 200, execution
    assert execution["execution"] == body["execution"]


def test_ios_late_substitution_is_confirmed_after_its_own_sets(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    items = workout["plan"]["items"]
    first = items[0]
    other = next(
        item["exercise_id"] for item in items[1:]
        if item["exercise_id"] != first["exercise_id"]
    )
    status, logged = _add_set(
        ios, token, workout["workout_id"], first,
        exercise_id=other,
        plan_item_index=0,
        substitutes_plan_item_index=0,
    )
    assert status == 200, logged
    assert logged["sets"][0]["substitutes_plan_item_index"] == 0
    status, body = _request(
        ios["base"],
        f"/api/ios/v1/workouts/{workout['workout_id']}/execution",
        method="POST",
        payload={
            "event_id": str(uuid.uuid4()),
            "change": "substitution",
            "plan_item_index": 0,
            "exercise_id": other,
        },
        token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, body
    change = body["execution"]["substitutions"][0]
    assert change["exercise_id"] == other
    assert change["late_confirmation"] is True


def test_ios_execution_events_are_idempotent_and_analysable(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    item = _first_item(issued["plan"])
    status, added = _add_set(ios, token, workout["workout_id"], item)
    assert status == 200, added
    set_id = added["sets"][-1]["set_id"]

    # Give the synthetic session enough elapsed time for a set and rest without inventing
    # future timestamps in the API request.
    workout_start = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=60)
    store = db.Store(ios["path"])
    try:
        store.connection.execute(
            "UPDATE workout_session SET started_at = ? WHERE workout_id = ?",
            (workout_start.isoformat(), workout["workout_id"]),
        )
        store.connection.commit()
    finally:
        store.close()

    def stamp(offset):
        return (workout_start + datetime.timedelta(seconds=offset)).isoformat()

    event_ids = [str(uuid.uuid4()) for _ in range(4)]
    events = [
        {"event_id": event_ids[0], "event_type": "set_started",
         "occurred_at": stamp(1), "local_set_id": "local-set-1"},
        {"event_id": event_ids[1], "event_type": "set_completed",
         "occurred_at": stamp(21), "local_set_id": "local-set-1", "set_id": set_id},
        {"event_id": event_ids[2], "event_type": "rest_started",
         "occurred_at": stamp(22), "payload": {"prescribed_rest_s": 60}},
        {"event_id": event_ids[3], "event_type": "rest_completed",
         "occurred_at": stamp(27)},
    ]
    key = uuid.uuid4().hex
    status, result = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/execution-events",
        method="POST", payload={"events": events}, token=token, key=key,
    )
    assert status == 200, result
    assert result["accepted"] == event_ids
    assert result["duplicates"] == []
    assert _scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_execution_event WHERE workout_id = ?",
        (workout["workout_id"],),
    ) == 4

    status, replay = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/execution-events",
        method="POST", payload={"events": events}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, replay
    assert replay["accepted"] == []
    assert replay["duplicates"] == event_ids

    status, analytics = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/execution",
        token=token,
    )
    assert status == 200, analytics
    assert analytics["data_quality"]["event_count"] == 4
    assert analytics["sets"][0]["duration_s"] == 20
    assert analytics["rests"][0]["actual_rest_s"] == 5
    assert analytics["rests"][0]["deviation_s"] == -55
    assert analytics["summary"]["active_lifting_s"] == 20
    assert analytics["summary"]["recorded_recovery_s"] == 5

    status, web_analytics = _request(
        ios["base"], f"/api/history/{workout['workout_id']}/execution"
    )
    assert status == 200, web_analytics
    assert web_analytics["data_quality"]["event_count"] == 4


def test_ios_execution_analytics_keeps_overlapping_superset_exercises(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout

    workout_start = datetime.datetime.now(datetime.UTC) - datetime.timedelta(seconds=120)
    store = db.Store(ios["path"])
    try:
        store.connection.execute(
            "UPDATE workout_session SET started_at = ? WHERE workout_id = ?",
            (workout_start.isoformat(), workout["workout_id"]),
        )
        store.connection.commit()
    finally:
        store.close()

    def stamp(offset):
        return (workout_start + datetime.timedelta(seconds=offset)).isoformat()

    # A superset: both exercises start while the other is still running, and each ends on its
    # own. A single "currently open exercise" slot would silently drop the first start.
    events = [
        {"event_id": str(uuid.uuid4()), "event_type": "exercise_started",
         "occurred_at": stamp(1), "plan_item_index": 0},
        {"event_id": str(uuid.uuid4()), "event_type": "exercise_started",
         "occurred_at": stamp(2), "plan_item_index": 1},
        {"event_id": str(uuid.uuid4()), "event_type": "exercise_completed",
         "occurred_at": stamp(31), "plan_item_index": 0},
        {"event_id": str(uuid.uuid4()), "event_type": "exercise_completed",
         "occurred_at": stamp(41), "plan_item_index": 1},
    ]
    status, result = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/execution-events",
        method="POST", payload={"events": events}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, result

    status, analytics = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/execution",
        token=token,
    )
    assert status == 200, analytics
    assert [item["plan_item_index"] for item in analytics["exercises"]] == [0, 1]
    assert analytics["exercises"][0]["duration_s"] == 30
    assert analytics["exercises"][1]["duration_s"] == 39
    assert analytics["data_quality"]["exercise_started_events"] == 2
    assert analytics["data_quality"]["exercise_completed_events"] == 2
    # Overlapping intervals leave no gap between the two, so they contribute no transition.
    assert analytics["summary"]["exercise_transition_s"] == 0


def test_ios_execution_events_reject_bad_timestamps_atomically(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    valid = {
        "event_id": str(uuid.uuid4()), "event_type": "set_started",
        "occurred_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "local_set_id": "local-set-1",
    }
    invalid = {
        "event_id": str(uuid.uuid4()), "event_type": "set_started",
        "occurred_at": "2000-01-01T00:00:00+00:00",
        "local_set_id": "local-set-2",
    }
    status, result = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/execution-events",
        method="POST", payload={"events": [valid, invalid]}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 409, result
    assert _scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_execution_event WHERE workout_id = ?",
        (workout["workout_id"],),
    ) == 0

def test_ios_exercise_library_detail_e1rm_and_history(ios):
    token, _ = _paired(ios)
    status, detail = _request(
        ios["base"], "/api/ios/v1/exercises/competition_squat", token=token
    )
    assert status == 200, detail
    assert detail["exercise"]["id"] == "competition_squat"
    assert detail["exercise"]["display"] == "Competition Squat"
    assert detail["properties"]["pattern"] == "squat"
    assert detail["e1rm_applicable"] is True
    assert detail["e1rm"]["exercise_id"] == "competition_squat"
    assert detail["e1rm"]["summary"]["n"] >= 1
    assert detail["e1rm"]["basis"] == "raw_formula_epley_rir"

    # bench_press has no explicit e1rm_applicable field; the endpoint must use the shared
    # structural default rather than treating absence as false.
    status, default_applicable = _request(
        ios["base"], "/api/ios/v1/exercises/bench_press", token=token
    )
    assert status == 200, default_applicable
    assert default_applicable["e1rm_applicable"] is True

    status, history = _request(
        ios["base"], "/api/ios/v1/exercises/competition_squat/history?limit=1",
        token=token,
    )
    assert status == 200, history
    assert history["exercise_id"] == "competition_squat"
    assert history["total"] >= 1
    assert history["sessions"]
    assert history["sessions"][0]["sets"]

    status, not_applicable = _request(
        ios["base"], "/api/ios/v1/exercises/medicine_ball_chest_pass",
        token=token,
    )
    assert status == 200, not_applicable
    assert not_applicable["e1rm_applicable"] is False
    assert not_applicable["e1rm"] is None

    status, missing = _request(
        ios["base"], "/api/ios/v1/exercises/not_an_exercise", token=token
    )
    assert status == 404, missing


def test_top_set_setting_is_validated_and_echoed(ios):
    token, _ = _paired(ios)
    status, accepted = _issue(
        ios, token, wait=False,
        body={"settings": {"session_type": "squat", "top_set_intent": "required"}},
    )
    assert status == 202, accepted
    assert accepted["settings"]["top_set_intent"] == "required"

    status, rejected = _issue(
        ios, token, wait=False,
        body={"settings": {"top_set_intent": "ask"}},
    )
    assert status == 400, rejected
    assert rejected["code"] == "validation_failed"
    assert rejected["fields"]["top_set_intent"] == (
        "must be off, preferred or required"
    )

    # The retired boolean is no longer part of the closed request schema.
    status, rejected = _issue(
        ios, token, wait=False,
        body={"settings": {"top_set": True}},
    )
    assert status == 400, rejected
    assert rejected["code"] == "unknown_field"
    assert rejected["fields"]["top_set"] == "not accepted"


def test_top_set_setting_reaches_the_builder(ios, monkeypatch):
    from strength_coach.web import ios_plan_worker

    calls = []
    original = ios_plan_worker.build_prescription

    def spy(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(ios_plan_worker, "build_prescription", spy)
    token, _ = _paired(ios)
    status, state = _issue(
        ios, token,
        body={"settings": {"session_type": "squat", "top_set_intent": "off"}},
    )
    assert status == 200, state
    assert calls, "the plan builder was not called"
    assert calls[-1]["top_set_intent"] == "off"
    assert state["settings"]["top_set_intent"] == "off"


def test_technique_throttle_setting_is_validated_and_echoed(ios):
    """MOD-TECH-001 is a per-session request, not stored state, so it is a request setting."""
    token, _ = _paired(ios)
    status, accepted = _issue(
        ios, token, wait=False, body={"settings": {"technique_throttle": True}},
    )
    assert status == 202, accepted
    assert accepted["settings"]["technique_throttle"] is True

    status, rejected = _issue(
        ios, token, wait=False, body={"settings": {"technique_throttle": "yes"}},
    )
    assert status == 400, rejected
    assert rejected["code"] == "validation_failed"
    assert rejected["fields"]["technique_throttle"] == "must be true or false"

    # Omitted stays omitted: an older client's echoed settings are unchanged.
    status, default = _issue(ios, token, wait=False, body={})
    assert status == 202, default
    assert "technique_throttle" not in default["settings"]


def test_technique_throttle_setting_reaches_the_builder(ios, monkeypatch):
    from strength_coach.web import ios_plan_worker

    calls = []
    original = ios_plan_worker.build_prescription

    def spy(*args, **kwargs):
        calls.append(kwargs)
        return original(*args, **kwargs)

    monkeypatch.setattr(ios_plan_worker, "build_prescription", spy)
    token, _ = _paired(ios)
    status, state = _issue(
        ios, token, body={"settings": {"technique_throttle": True}},
    )
    assert status == 200, state
    assert calls, "the plan builder was not called"
    assert calls[-1]["technique_throttle"] is True


def test_queue_selection_is_fifo(tmp_path):
    """The dispatcher picks the oldest eligible request, not the newest."""
    from strength_coach.store import ios_workflow

    store = db.Store(tmp_path / "coach.db")
    try:
        conn = store.connection
        # One live row per device, so FIFO needs two devices — the dispatcher serves them in
        # creation order, which is the whole point of the selection query.
        for device in ("device-a", "device-b"):
            conn.execute(
                "INSERT INTO ios_device (device_id, label, token_hash, created_at) "
                "VALUES (?, 'iPhone', ?, '2026-01-01T00:00:00+00:00')",
                (device, "hash-" + device),
            )
        for order, plan_id, device in ((1, "older", "device-a"), (2, "newer", "device-b")):
            conn.execute(
                "INSERT INTO ios_issued_plan "
                "(issued_plan_id, device_id, status, requested_session_type, settings_json, "
                " build_inputs_json, for_date, readiness_json, created_at, "
                " request_expires_at) "
                "VALUES (?, ?, 'queued', 'auto', '{}', '{}', '2026-01-02', '{}', "
                "        ?, '2999-01-01T00:00:00+00:00')",
                (plan_id, device, f"2026-01-02T0{order}:00:00+00:00"),
            )
        selected = ios_workflow.select_next_request(conn, "2026-01-02T10:00:00+00:00")
        assert selected["issued_plan_id"] == "older"
    finally:
        store.close()


def _activity_key(seed: str) -> str:
    import hashlib

    return hashlib.sha256(seed.encode()).hexdigest()


def _workout_payload(key: str, day: str = "2026-11-18") -> dict:
    return {
        "key": key,
        "activity_type": "HKWorkoutActivityTypeTraditionalStrengthTraining",
        "started_at": f"{day}T18:00:00+00:00",
        "ended_at": f"{day}T19:00:00+00:00",
        "duration_s": 3600,
        "source_name": "Apple Watch",
        "avg_heart_rate": 128,
        "max_heart_rate": 165,
    }


def _sample_payload(workout_key: str, index: int, day: str = "2026-11-18") -> dict:
    return {
        "key": _activity_key(f"sample-{index}"),
        "workout_key": workout_key,
        "kind": "heart_rate",
        "sampled_at": f"{day}T18:{index:02d}:00+00:00",
        "value": 120.0 + index,
        "unit": "count/min",
        "association": "workout",
        "source_name": "Apple Watch",
    }


def test_healthkit_activity_uploads_workouts_then_samples(ios):
    token, _ = _paired(ios)
    workout_key = _activity_key("workout-1")
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/workouts", method="POST",
        payload={"workouts": [_workout_payload(workout_key)]}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["created"] == 1 and body["existing"] == 0
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM external_workout")) == 1

    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
        payload={"samples": [_sample_payload(workout_key, 0), _sample_payload(workout_key, 1)]},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["created"] == 2
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM health_sample")) == 2
    assert _scalar(ios["path"], "SELECT association FROM health_sample LIMIT 1") == "workout"

    # Repeating both uploads is a no-op: the phone retries, the corpus does not grow.
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/workouts", method="POST",
        payload={"workouts": [_workout_payload(workout_key)]}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200 and body["existing"] == 1, body
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
        payload={"samples": [_sample_payload(workout_key, 0)]}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200 and body["existing"] == 1, body
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM health_sample")) == 2


def test_healthkit_activity_accepts_a_16_byte_uuid_key(ios):
    """The phone sends HealthKit UUIDs (16 bytes), not the export's 32-byte digests."""
    token, _ = _paired(ios)
    workout_key = uuid.uuid4().hex
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/workouts", method="POST",
        payload={"workouts": [_workout_payload(workout_key)]}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["created"] == 1
    assert int(_scalar(ios["path"], "SELECT length(external_key) FROM external_workout")) == 16


def test_healthkit_samples_require_their_workout_first(ios):
    """An unknown-workout sample is rejected per item, not a whole-batch 400."""
    token, _ = _paired(ios)
    orphan = _sample_payload(_activity_key("missing"), 0)
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
        payload={"samples": [orphan]}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["created"] == 0
    assert body["rejected"] == 1
    assert body["rejected_keys"] == [orphan["key"]]


def test_healthkit_sample_batch_survives_malformed_items(ios):
    """Malformed/unknown samples reject per item; valid samples and metrics commit."""
    token, _ = _paired(ios)
    workout_key = _activity_key("malformed-batch-workout")
    status, _ = _request(
        ios["base"], "/api/ios/v1/healthkit/workouts", method="POST",
        payload={"workouts": [_workout_payload(workout_key)]}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200
    valid = _sample_payload(workout_key, 0)
    malformed = dict(_sample_payload(workout_key, 1), value="not-a-number")
    unknown_kind = dict(_sample_payload(workout_key, 2), kind="bogus_kind")
    orphan = _sample_payload(_activity_key("no-such-workout"), 3)
    metrics = [{
        "key": uuid.uuid4().hex, "kind": "vo2max",
        "measured_at": "2026-11-18T07:00:00+00:00", "value": 51.4,
        "method": "Apple Watch",
    }]
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
        payload={
            "samples": [malformed, valid, unknown_kind, orphan, "not-an-object"],
            "metrics": metrics,
        },
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["created"] == 1
    assert body["rejected"] == 4
    assert set(body["rejected_keys"]) == {
        malformed["key"], unknown_kind["key"], orphan["key"],
    }
    assert body["metrics"]["written"] == 1
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM health_sample")) == 1


def test_healthkit_activity_requires_pairing(ios):
    status, _body = _request(
        ios["base"], "/api/ios/v1/healthkit/workouts", method="POST",
        payload={"workouts": [_workout_payload(_activity_key("x"))]}, token="nope",
        key=uuid.uuid4().hex,
    )
    assert status == 401


def test_healthkit_activity_carries_effort_and_vo2max(ios):
    token, _ = _paired(ios)
    workout_key = uuid.uuid4().hex
    payload = _workout_payload(workout_key)
    payload["srpe"] = 7
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/workouts", method="POST",
        payload={"workouts": [payload]}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert float(_scalar(ios["path"], "SELECT srpe FROM external_workout")) == 7.0

    metric_key = uuid.uuid4().hex
    metrics = [{
        "key": metric_key, "kind": "vo2max", "measured_at": "2026-11-18T07:00:00+00:00",
        "value": 51.4, "method": "Apple Watch",
    }]
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
        payload={"samples": [], "metrics": metrics}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["metrics"]["written"] == 1
    assert float(_scalar(ios["path"],
        "SELECT value FROM measurement WHERE metric_key='vo2max'")) == 51.4

    # Re-sending the same metric is a no-op: identity is the HealthKit UUID.
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
        payload={"samples": [], "metrics": metrics}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert int(_scalar(ios["path"],
        "SELECT COUNT(*) FROM measurement WHERE metric_key='vo2max'")) == 1


def test_vo2max_is_content_idempotent_across_key_schemes(ios):
    """A re-sync of history must not duplicate the export's rows, which carry different keys."""
    token, _ = _paired(ios)
    metrics = [{
        "key": uuid.uuid4().hex, "kind": "vo2max",
        "measured_at": "2026-11-18T07:00:00+00:00", "value": 51.4, "method": "Apple Watch",
    }]
    for _ in range(2):
        status, body = _request(
            ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
            payload={"samples": [], "metrics": metrics}, token=token, key=uuid.uuid4().hex,
        )
        assert status == 200, body
    assert int(_scalar(ios["path"],
        "SELECT COUNT(*) FROM measurement WHERE metric_key='vo2max'")) == 1


def test_ios_activity_summary_is_authenticated_and_shaped(ios):
    token, _ = _paired(ios)
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/activity/summary?weeks=4", token=token
    )
    assert status == 200, body
    assert set(body) == {"summary", "assessment", "recent"}
    assert body["summary"]["policy"]["equivalent_rule"] == "moderate + 2 * vigorous"
    assert len(body["summary"]["weeks"]) == 4  # empty weeks are present, not omitted
    assert all(week["equivalent_minutes"] == 0 for week in body["summary"]["weeks"])
    assert body["recent"] == []

    # The longevity block ships with the same payload, so the phone and the web panel cannot
    # disagree about the week. Optional blocks stay off unless requested.
    assessment = body["assessment"]
    assert assessment["reference"]["min_minutes"] == 150.0
    assert assessment["reference"]["role"] == "context, not a target"
    assert assessment["current_week"]["equivalent_minutes"] == 0
    assert assessment["vo2max"]["status"] == "absent"
    assert assessment["time_in_zone"] is None
    assert assessment["patterns"] is None

    status, _ = _request(ios["base"], "/api/ios/v1/healthkit/activity/summary", token="nope")
    assert status == 401


def test_activity_batch_survives_one_conflicting_sample(ios):
    token, _ = _paired(ios)
    workout_key = _activity_key("tolerance-workout")
    status, _ = _request(
        ios["base"], "/api/ios/v1/healthkit/workouts", method="POST",
        payload={"workouts": [_workout_payload(workout_key)]}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200
    first = _sample_payload(workout_key, 0)
    status, _ = _request(
        ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
        payload={"samples": [first]}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200

    conflicting = dict(first, value=199.0)  # same identity, different value
    fresh = _sample_payload(workout_key, 1)
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
        payload={"samples": [conflicting, fresh]}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["created"] == 1
    assert body["rejected"] == 1
    assert body["rejected_keys"] == [first["key"]]


def test_workout_identity_conflict_is_rejected_per_item(ios, capsys):
    token, _ = _paired(ios)
    conflict_key = _activity_key("conflict-workout")
    first = _workout_payload(conflict_key)
    status, _ = _request(
        ios["base"], "/api/ios/v1/healthkit/workouts", method="POST",
        payload={"workouts": [first]}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200

    conflicting = dict(first, duration_s=1800)  # same key, different immutable field
    fresh = _workout_payload(_activity_key("fresh-workout"), day="2026-11-19")
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/workouts", method="POST",
        payload={"workouts": [conflicting, fresh]}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["created"] == 1
    assert body["rejected"] == 1
    assert body["rejected_keys"] == [conflict_key]
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM external_workout")) == 2
    assert int(_scalar(
        ios["path"],
        "SELECT duration_s FROM external_workout WHERE external_key = ?",
        (bytes.fromhex(conflict_key),),
    )) == 3600
    # The phone only receives the key; the server log must name the field that conflicted.
    err = capsys.readouterr().err
    assert f"rejected workout {conflict_key}" in err
    assert "different duration_s" in err


def test_malformed_workout_is_rejected_per_item(ios):
    token, _ = _paired(ios)
    bad_key = _activity_key("malformed-workout")
    bad = dict(_workout_payload(bad_key), duration_s=0)
    fresh = _workout_payload(_activity_key("valid-after-bad"), day="2026-11-19")
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/workouts", method="POST",
        payload={"workouts": [bad, fresh]}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["created"] == 1
    assert body["rejected"] == 1
    assert body["rejected_keys"] == [bad_key]
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM external_workout")) == 1


def test_pre_cutoff_workout_is_rejected_server_side(ios):
    token, _ = _paired(ios)
    store = db.Store(ios["path"])
    store.connection.execute(
        "INSERT INTO cardio_sync_state (name, value, updated_at) VALUES "
        "('history_cutoff', '2026-11-17T17:49:23+00:00', '2026-11-17T18:00:00+00:00')"
    )
    store.connection.commit()
    store.close()
    old = _workout_payload(_activity_key("pre-cutoff"), day="2026-01-05")
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/workouts", method="POST",
        payload={"workouts": [old]}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["rejected"] == 1
    assert body["rejected_keys"] == [old["key"]]
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM external_workout")) == 0


def test_retired_cardio_route_answers_410(ios):
    status, _body = _request(ios["base"], "/api/cardio", token=None)
    assert status == 410


def test_today_includes_the_programme_header(ios):
    token, _ = _paired(ios)
    status, body = _request(ios["base"], "/api/ios/v1/today", token=token)
    assert status == 200, body
    header = body.get("programme_header")
    assert header is not None
    assert set(header) >= {"trained_week", "deload"}
    assert "calendar_week" in header["deload"]


def test_today_serves_the_illness_state(ios):
    """MOD-ILL-001: Today carries the episode, so its controls need no issued plan."""
    token, _ = _paired(ios)
    status, body = _request(ios["base"], "/api/ios/v1/today", token=token)
    assert status == 200, body
    assert body["illness"] == {"active": False, "started_on": None, "day_count": 0}

    status, started = _request(
        ios["base"], "/api/ios/v1/illness", method="POST",
        payload={"action": "start"}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, started
    assert started["illness"]["active"] is True

    status, body = _request(ios["base"], "/api/ios/v1/today", token=token)
    assert status == 200, body
    assert body["illness"] == {
        "active": True, "started_on": ios["today"], "day_count": 1,
    }


def _window_metrics(kind, value, *, day="2026-11-17", key=None,
                    method="HealthKit: 7-day mean"):
    return [{
        "key": key or uuid.uuid4().hex, "kind": kind, "measured_at": day,
        "value": value, "method": method,
    }]


def test_healthkit_steps_and_sitting_land_as_device_measurements(ios):
    """Windowed assessments arrive already aggregated: one row per window, source device."""
    token, _ = _paired(ios)
    metrics = (
        _window_metrics("steps_per_day", 8421.5)
        + _window_metrics("sitting_hours_per_day", 7.25,
                          method="HealthKit: 24h - Apple Watch stand time")
    )
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
        payload={"samples": [], "metrics": metrics}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["metrics"] == {"written": 2, "skipped": 0}

    stored = _row(ios["path"],
                  "SELECT value, source, measured_on, method FROM measurement "
                  "WHERE metric_key='steps_per_day'")
    assert float(stored["value"]) == 8421.5
    assert stored["source"] == "device"
    assert stored["measured_on"] == "2026-11-17"
    assert stored["method"] == "HealthKit: 7-day mean"
    sitting = _row(ios["path"],
                   "SELECT value, source, method FROM measurement "
                   "WHERE metric_key='sitting_hours_per_day'")
    assert float(sitting["value"]) == 7.25
    assert sitting["source"] == "device"
    assert "stand time" in sitting["method"]


def test_window_metric_replay_is_a_no_op(ios):
    """The window key is the identity, so re-syncing the same week writes nothing."""
    token, _ = _paired(ios)
    metrics = _window_metrics("steps_per_day", 9000.0, key=uuid.uuid4().hex)
    for _ in range(2):
        status, body = _request(
            ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
            payload={"samples": [], "metrics": metrics}, token=token, key=uuid.uuid4().hex,
        )
        assert status == 200, body
    assert body["metrics"] == {"written": 0, "skipped": 0}
    assert int(_scalar(ios["path"],
        "SELECT COUNT(*) FROM measurement WHERE metric_key='steps_per_day'")) == 1


def test_window_metric_out_of_range_is_skipped_not_fatal(ios):
    """One implausible reading must not cost the rest of the batch."""
    token, _ = _paired(ios)
    metrics = (
        _window_metrics("steps_per_day", 900000.0)
        + _window_metrics("sitting_hours_per_day", 6.5,
                          method="HealthKit: 24h - Apple Watch stand time")
    )
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
        payload={"samples": [], "metrics": metrics}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    assert body["metrics"] == {"written": 1, "skipped": 1}
    assert int(_scalar(ios["path"],
        "SELECT COUNT(*) FROM measurement WHERE metric_key='steps_per_day'")) == 0


def test_unknown_metric_kind_is_still_rejected(ios):
    token, _ = _paired(ios)
    status, body = _request(
        ios["base"], "/api/ios/v1/healthkit/samples", method="POST",
        payload={"samples": [], "metrics": _window_metrics("sleep_hours", 7.5)},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 400
    assert "unsupported metric kind" in json.dumps(body)


def test_the_issued_plan_names_its_execution(ios):
    """D1: the execution is minted at issue, so a start made offline can be adopted later."""
    token, _ = _paired(ios)
    status, issued = _issue(ios, token, wait=False)
    assert status == 202, issued
    assert uuid.UUID(issued["execution_id"])

    state = _wait_for_plan(ios, token)
    assert state["status"] == "ready", state
    assert state["execution_id"] == issued["execution_id"]


def test_start_binds_the_named_execution(ios):
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    status, started = _start(
        ios, token, state["issued_plan_id"],
        body={
            "issued_plan_id": state["issued_plan_id"],
            "execution_id": state["execution_id"],
        },
    )
    assert status == 200, started
    assert started["workout_id"] == state["execution_id"]


def test_start_refuses_a_foreign_execution_id(ios):
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    status, rejected = _start(
        ios, token, state["issued_plan_id"],
        body={
            "issued_plan_id": state["issued_plan_id"],
            "execution_id": str(uuid.uuid4()),
        },
    )
    assert status == 409, rejected
    assert rejected["code"] == "execution_id_mismatch"


def test_start_binds_a_session_recorded_before_midnight(ios):
    """D13: the bind is judged by the recorded start, not by the sync time."""
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    today = datetime.date.today().isoformat()
    conn = db.Store(ios["path"]).connection
    try:
        conn.execute(
            "UPDATE ios_issued_plan SET for_date = ?, created_at = ?, plan_expires_at = ? "
            "WHERE issued_plan_id = ?",
            (
                yesterday,
                f"{yesterday}T23:50:00+00:00",
                f"{today}T03:50:00+00:00",
                state["issued_plan_id"],
            ),
        )
        conn.commit()
    finally:
        conn.close()

    status, started = _start(
        ios, token, state["issued_plan_id"],
        body={
            "issued_plan_id": state["issued_plan_id"],
            "execution_id": state["execution_id"],
            "started_at": f"{yesterday}T23:55:00+00:00",
        },
    )
    assert status == 200, started
    assert started["started_at"].startswith(f"{yesterday}T23:55")


def test_start_refuses_a_start_outside_the_plan_window(ios):
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    yesterday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    conn = db.Store(ios["path"]).connection
    try:
        conn.execute(
            "UPDATE ios_issued_plan SET created_at = ?, plan_expires_at = ? "
            "WHERE issued_plan_id = ?",
            (
                f"{yesterday}T20:00:00+00:00",
                f"{yesterday}T23:00:00+00:00",
                state["issued_plan_id"],
            ),
        )
        conn.commit()
    finally:
        conn.close()
    status, rejected = _start(
        ios, token, state["issued_plan_id"],
        body={
            "issued_plan_id": state["issued_plan_id"],
            "execution_id": state["execution_id"],
        },
    )
    assert status == 410, rejected
    assert rejected["code"] == "plan_expired"


def test_a_concurrent_session_does_not_block_the_bound_start(ios):
    """D1: the athlete may already have performed the session that is now syncing."""
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    today = datetime.date.today().isoformat()
    conn = db.Store(ios["path"]).connection
    try:
        conn.execute(
            "INSERT INTO workout_session "
            "(workout_id, for_date, session_type, status, plan_json, "
            " readiness_json, started_at) "
            "VALUES ('web-session', ?, 'squat', 'in_progress', '{}', '{}', ?)",
            (today, f"{today}T08:00:00+00:00"),
        )
        conn.commit()
    finally:
        conn.close()
    now = datetime.datetime.now(datetime.UTC)
    recorded = now - datetime.timedelta(minutes=5)
    issued_at = now - datetime.timedelta(minutes=10)
    conn = db.Store(ios["path"]).connection
    try:
        conn.execute(
            "UPDATE ios_issued_plan SET created_at = ? WHERE issued_plan_id = ?",
            (issued_at.isoformat(), state["issued_plan_id"]),
        )
        conn.commit()
    finally:
        conn.close()
    status, started = _start(
        ios, token, state["issued_plan_id"],
        body={
            "issued_plan_id": state["issued_plan_id"],
            "execution_id": state["execution_id"],
            "started_at": recorded.isoformat(),
        },
    )
    assert status == 200, started
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_session WHERE status = 'in_progress'",
    )) == 2


def test_the_web_start_warns_when_a_phone_plan_is_pending(ios):
    """D1: a pending phone plan is a confirmation, not a silent duplicate."""
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    status, rejected = _request(ios["base"], "/api/workout/start", method="POST", payload={})
    assert status == 409, rejected
    assert rejected["code"] == "plan_pending_for_phone"

    # The confirmation overrides the warning and falls through to ordinary validation.
    status, allowed = _request(
        ios["base"], "/api/workout/start", method="POST",
        payload={"start_anyway": True},
    )
    assert status == 400, allowed
    assert allowed.get("code") != "plan_pending_for_phone"



def test_the_plan_ships_the_offline_load_catalogue(ios):
    """D9: the phone substitutes offline from a server-built catalogue, not its own maths."""
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    built = state["load_catalogue"]
    assert built is not None
    assert built["catalogue_version"] == "load-catalogue/v1"
    assert built["as_of"] == state["for_date"]
    assert len(built["exercises"]) >= 100
    squat = built["exercises"]["competition_squat"]
    assert squat["load_source"] == "e1rm"
    assert squat["increment_kg"] > 0


def test_an_offline_substitution_sends_the_shipped_catalogue_prefill(ios):
    """D9: the phone applies the shipped catalogue and the server verifies the value it showed."""
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(
        ios, token, issued["issued_plan_id"],
        body={
            "issued_plan_id": issued["issued_plan_id"],
            "execution_id": issued["execution_id"],
        },
    )
    assert status == 200, workout
    items = workout["plan"]["items"]
    first = items[0]
    other = next(
        item["exercise_id"] for item in items[1:]
        if item["exercise_id"] != first["exercise_id"]
    )
    built = issued["load_catalogue"]
    entry = built["exercises"][other]
    if bool(first.get("essential")):
        base = entry["base_load_kg"]
        assert base is not None, entry
        raw = base / (1 + (int(first["reps_low"]) + int(first.get("rir_target") or 0)) / 30)
    else:
        raw = entry["accessory_load_kg"]
        assert raw is not None, entry
    increment = entry["increment_kg"]
    expected = int(raw / increment) * increment

    status, body = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/execution",
        method="POST",
        payload={
            "event_id": str(uuid.uuid4()),
            "change": "substitution",
            "plan_item_index": 0,
            "exercise_id": other,
            "prefill_load_kg": expected,
            "prefill_catalogue_version": built["catalogue_version"],
        },
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, body
    substitution = body["execution"]["substitutions"][0]
    assert substitution["prefill_reason"] == "client_applied"
    assert substitution["prefill_verified"] is True
    assert substitution["prefill_load_kg"] == pytest.approx(expected)
    assert substitution["prefill_expected_load_kg"] == pytest.approx(expected)



def test_a_late_set_is_applied_then_refused_once_the_window_closes(ios, monkeypatch):
    """D8 end to end: a completed session accepts late work, then preserves a late arrival."""
    from strength_coach import reconciliation

    token, phone = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    status, started = _start(
        ios, token, state["issued_plan_id"],
        body={"issued_plan_id": state["issued_plan_id"],
              "execution_id": state["execution_id"]},
    )
    assert status == 200, started
    workout_id = started["workout_id"]

    monkeypatch.setattr(reconciliation, "window_days", lambda conn=None: 0)
    status, done = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete", method="POST",
        payload={"session_rpe": 7, "not_recorded": False, "pending_devices": ["watch-1"]},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, done
    store = db.Store(ios["path"])
    try:
        assert reconciliation.state(store.connection, workout_id)["state"] == "closed"
    finally:
        store.close()

    status, refused = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/sets", method="POST",
        payload={"exercise_id": "bench_press", "load_kg": 90.0, "reps": 5, "rir": 2,
                 "set_index": 4},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 409, refused
    assert refused["code"] == "reconciliation_window_closed"
    rejected = _scalar(
        ios["path"],
        "SELECT payload_json FROM workout_event WHERE workout_id = ? "
        "AND event_type = 'late_rejected' ORDER BY event_id DESC LIMIT 1",
        (workout_id,),
    )
    assert phone["device_id"] in rejected
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_event WHERE workout_id = ? AND event_type = 'late_rejected'",
        (workout_id,),
    )) == 1



def test_resolving_a_pending_device_settles_the_window(ios):
    """D8: a synced watch must not leave the session pending for the rest of the week."""
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    status, started = _start(
        ios, token, state["issued_plan_id"],
        body={"issued_plan_id": state["issued_plan_id"],
              "execution_id": state["execution_id"]},
    )
    assert status == 200, started
    workout_id = started["workout_id"]

    status, done = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete", method="POST",
        payload={"session_rpe": 7, "not_recorded": False, "pending_devices": ["watch-1"]},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, done
    status, summary = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/summary", token=token,
    )
    assert status == 200, summary
    assert summary["summary"]["reconciliation"]["state"] == "open"
    assert summary["summary"]["reconciliation"]["pending_devices"] == ["watch-1"]

    status, settled = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/reconciliation", method="POST",
        payload={"device_id": "watch-1"}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, settled
    assert settled["reconciliation"]["state"] == "closed"

    status, final = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/summary", token=token,
    )
    assert status == 200, final
    assert final["summary"]["reconciliation"]["state"] == "closed"
    assert final["summary"]["reconciliation"]["pending_devices"] == []



def test_the_whole_offline_flow_reconciles_end_to_end(ios):
    """S1-S4 in one conversation: adopt, log, finish with a pending watch, late work, settle."""
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    now = datetime.datetime.now(datetime.UTC)
    issued_at = now - datetime.timedelta(minutes=15)
    conn = db.Store(ios["path"]).connection
    try:
        conn.execute(
            "UPDATE ios_issued_plan SET created_at = ? WHERE issued_plan_id = ?",
            (issued_at.isoformat(), state["issued_plan_id"]),
        )
        conn.commit()
    finally:
        conn.close()

    started_at = now - datetime.timedelta(minutes=10)
    status, started = _start(
        ios, token, state["issued_plan_id"],
        body={"issued_plan_id": state["issued_plan_id"],
              "execution_id": state["execution_id"],
              "started_at": started_at.isoformat()},
    )
    assert status == 200, started
    workout_id = started["workout_id"]
    exercise = started["plan"]["items"][0]["exercise_id"]
    sets_url = f"/api/ios/v1/workouts/{workout_id}/sets"

    for index in (1, 2):
        status, logged = _request(
            ios["base"], sets_url, method="POST",
            payload={"exercise_id": exercise, "load_kg": 140.0, "reps": 3, "rir": 2,
                     "set_index": index,
                     "performed_at": (started_at + datetime.timedelta(minutes=index)).isoformat()},
            token=token, key=uuid.uuid4().hex,
        )
        assert status == 200, logged

    status, done = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete", method="POST",
        payload={"session_rpe": 8, "not_recorded": False, "pending_devices": ["watch-1"]},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, done

    status, open_summary = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/summary", token=token,
    )
    assert status == 200, open_summary
    assert open_summary["summary"]["reconciliation"]["state"] == "open"
    assert int(_scalar(ios["path"],
        "SELECT COUNT(*) FROM clean_set WHERE session_id = ?", (workout_id,))) == 2

    late_at = started_at + datetime.timedelta(minutes=7)
    status, late = _request(
        ios["base"], sets_url, method="POST",
        payload={"exercise_id": exercise, "load_kg": 145.0, "reps": 3, "rir": 1,
                 "set_index": 3, "performed_at": late_at.isoformat()},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, late
    assert int(_scalar(ios["path"],
        "SELECT COUNT(*) FROM clean_set WHERE session_id = ?", (workout_id,))) == 3
    assert int(_scalar(ios["path"],
        "SELECT set_count FROM session WHERE session_id = ?", (workout_id,))) == 3
    # The late set keeps the instant it was performed, not the moment it synced.
    assert _scalar(ios["path"],
        "SELECT created_at FROM workout_set WHERE workout_id = ? ORDER BY set_id DESC LIMIT 1",
        (workout_id,)).startswith(late_at.isoformat(timespec="milliseconds"))

    status, settled = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/reconciliation", method="POST",
        payload={"device_id": "watch-1"}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, settled
    status, final = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/summary", token=token,
    )
    assert status == 200, final
    assert final["summary"]["reconciliation"]["state"] == "closed"
    assert final["summary"]["reconciliation"]["pending_devices"] == []



def test_a_set_on_a_completed_session_without_a_window_keeps_the_old_refusal(ios):
    """Backwards compatibility: an unchanged client still sees 409 workout_not_active."""
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    status, started = _start(ios, token, state["issued_plan_id"])
    assert status == 200, started
    workout_id = started["workout_id"]
    status, done = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete", method="POST",
        payload={"session_rpe": 7, "not_recorded": False},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, done
    status, refused = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/sets", method="POST",
        payload={"exercise_id": "bench_press", "load_kg": 90.0, "reps": 5, "rir": 2},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 409, refused
    assert refused["code"] == "workout_not_active"


def test_late_form_and_telemetry_are_accepted_inside_the_window(ios):
    """WP2a: a rating and telemetry captured on the watch survive a phone-first finish."""
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    status, started = _start(
        ios, token, state["issued_plan_id"],
        body={"issued_plan_id": state["issued_plan_id"],
              "execution_id": state["execution_id"]},
    )
    assert status == 200, started
    workout_id = started["workout_id"]
    exercise = started["plan"]["items"][0]["exercise_id"]

    status, done = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete", method="POST",
        payload={"session_rpe": 7, "not_recorded": False, "pending_devices": ["watch-1"]},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, done

    status, rated = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/form", method="POST",
        payload={"exercise_id": exercise, "rating": 4, "note": "watch"},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, rated
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM session_form_rating WHERE session_id = ?", (workout_id,),
    )) == 1

    # Telemetry is observational: it is bounded by the session's timestamps, not by the window.
    at = started["started_at"]
    status, telemetry = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/execution-events", method="POST",
        payload={"events": [{"event_id": str(uuid.uuid4()), "event_type": "set_completed",
                             "occurred_at": at, "plan_item_index": 0}]},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, telemetry
    assert len(telemetry["accepted"]) == 1



def test_a_late_correction_keeps_the_set_identity(ios):
    """A correction is one event on the same set, not a remove-and-re-add."""
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    status, started = _start(
        ios, token, state["issued_plan_id"],
        body={"issued_plan_id": state["issued_plan_id"],
              "execution_id": state["execution_id"]},
    )
    assert status == 200, started
    workout_id = started["workout_id"]
    exercise = started["plan"]["items"][0]["exercise_id"]

    status, logged = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/sets", method="POST",
        payload={"exercise_id": exercise, "load_kg": 140.0, "reps": 3, "rir": 2,
                 "set_index": 1},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, logged
    set_id = logged["sets"][0]["set_id"]

    status, done = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete", method="POST",
        payload={"session_rpe": 7, "not_recorded": False, "pending_devices": ["watch-1"]},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, done

    status, corrected = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/update-set", method="POST",
        payload={"set_id": set_id, "load_kg": 145.0, "reps": 3, "rir": 1},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, corrected
    assert corrected["sets"][0]["set_id"] == set_id
    assert corrected["sets"][0]["load_kg"] == 145.0

    live = _scalar(
        ios["path"],
        "SELECT load_kg FROM clean_set s WHERE s.session_id = ? AND s.voided = 0 "
        "AND NOT EXISTS (SELECT 1 FROM clean_set child "
        "WHERE child.supersedes_id = s.set_id)",
        (workout_id,),
    )
    assert live == 145.0

    status, removed = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/remove-set", method="POST",
        payload={"set_id": set_id}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, removed
    status, refused = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/update-set", method="POST",
        payload={"set_id": set_id, "load_kg": 150.0, "reps": 3, "rir": 1},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 409, refused
    assert refused["code"] == "late_event_rejected"


def test_minimum_target_accepts_only_configured_choices():
    handler = object.__new__(web_server.Handler)
    for target in (30, 45, 60):
        settings = handler._ios_request_settings({
            "settings": {"minimum_session": True, "minimum_target_minutes": target},
        })
        assert settings["minimum_target_minutes"] == target


def test_minimum_target_rejects_intermediate_minutes():
    handler = object.__new__(web_server.Handler)
    with pytest.raises(ios_workflow.IOSWorkflowError) as exc:
        handler._ios_request_settings({
            "settings": {"minimum_session": True, "minimum_target_minutes": 35},
        })
    assert exc.value.status == 400
    assert exc.value.code == "validation_failed"
    assert "30, 45 or 60" in exc.value.message


def test_minimum_target_is_ignored_when_the_session_is_not_minimum():
    handler = object.__new__(web_server.Handler)
    settings = handler._ios_request_settings({
        "settings": {"minimum_session": False, "minimum_target_minutes": 35},
    })
    assert "minimum_target_minutes" not in settings



def test_a_stored_constraint_blocks_starting_an_already_published_plan(ios):
    """The plan is built first, then the rule is recorded: the gate is at start (DEC-STATE-04)."""
    token, _ = _paired(ios)
    _, state = _issue(ios, token)
    assert state["status"] == "ready", state
    first_item = state["plan"]["items"][0]["exercise_id"]

    store = db.Store(ios["path"])
    try:
        from strength_coach.store import repositories

        repositories.append_athlete_constraint(
            store.connection,
            kind="contraindication",
            region="low_back",
            severity="hard_exclude",
            forbidden_exercises=[first_item],
            since=ios["today"],
        )
    finally:
        store.close()

    status, body = _start(ios, token, state["issued_plan_id"])
    assert status == 409, body
    assert body["code"] == "plan_not_executable"
    assert first_item in body["details"]["exercise_ids"]


def test_a_request_the_constraints_forbid_fails_instead_of_publishing(ios):
    """A session the athlete cannot start is never issued as `ready` (DEC-STATE-04)."""
    token, _ = _paired(ios)
    store = db.Store(ios["path"])
    try:
        from strength_coach.store import repositories

        # The requested session's main lift is excluded: the engine refuses to route around
        # the primary lift, so the honest answer is a failure naming it.
        repositories.append_athlete_constraint(
            store.connection,
            kind="contraindication",
            region="low_back",
            severity="hard_exclude",
            forbidden_patterns=["squat"],
            since=ios["today"],
        )
    finally:
        store.close()

    _, state = _issue(ios, token, body={"settings": {"session_type": "squat"}})
    assert state["status"] == "error", state
    assert state["error"]["code"] == "constraint_veto"
    # The failure names the blocked lift, so the athlete knows what to resolve.
    assert "squat" in state["error"]["message"]
    assert state["error"]["message"].startswith("a recorded constraint forbids")
    assert state["plan"] is None

def test_a_late_addition_is_accepted_inside_the_window(ios):
    """P4: an addition authored before the phone finished lands after completion."""
    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    now = datetime.datetime.now(datetime.UTC)
    conn = db.Store(ios["path"]).connection
    try:
        conn.execute(
            "UPDATE ios_issued_plan SET created_at = ? WHERE issued_plan_id = ?",
            ((now - datetime.timedelta(minutes=15)).isoformat(), state["issued_plan_id"]),
        )
        conn.commit()
    finally:
        conn.close()
    status, started = _start(
        ios, token, state["issued_plan_id"],
        body={"issued_plan_id": state["issued_plan_id"],
              "execution_id": state["execution_id"],
              "started_at": (now - datetime.timedelta(minutes=10)).isoformat()},
    )
    assert status == 200, started
    workout_id = started["workout_id"]
    item = started["plan"]["items"][0]
    after = item.get("order_index", 0)
    status, done = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete", method="POST",
        payload={"session_rpe": 8, "not_recorded": False, "pending_devices": ["watch-1"]},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, done

    event_id = str(uuid.uuid4())
    status, added = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/execution", method="POST",
        payload={
            "event_id": event_id,
            "change": "addition",
            "after_item_index": after,
            "exercise_id": "face_pull",
            "reps_low": 12,
            "reps_high": 12,
            "rir_target": 2,
        },
        token=token, key=uuid.uuid4().hex,
    )

    assert status == 200, added
    assert added["execution"]["additions"][0]["exercise_id"] == "face_pull"
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_event "
        "WHERE workout_id = ? AND event_type = 'addition' "
        "AND json_extract(payload_json, '$.late') = 1",
        (workout_id,),
    )) == 1

def test_a_late_addition_after_the_window_is_preserved(ios, monkeypatch):
    """P4/P5: past the window the addition is refused, preserved, and visible in the log."""
    from strength_coach import reconciliation

    token, _ = _paired(ios)
    status, state = _issue(ios, token)
    assert status == 200, state
    now = datetime.datetime.now(datetime.UTC)
    conn = db.Store(ios["path"]).connection
    try:
        conn.execute(
            "UPDATE ios_issued_plan SET created_at = ? WHERE issued_plan_id = ?",
            ((now - datetime.timedelta(minutes=15)).isoformat(), state["issued_plan_id"]),
        )
        conn.commit()
    finally:
        conn.close()
    status, started = _start(
        ios, token, state["issued_plan_id"],
        body={"issued_plan_id": state["issued_plan_id"],
              "execution_id": state["execution_id"],
              "started_at": (now - datetime.timedelta(minutes=10)).isoformat()},
    )
    assert status == 200, started
    workout_id = started["workout_id"]
    monkeypatch.setattr(reconciliation, "window_days", lambda conn=None: 0)
    status, done = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete", method="POST",
        payload={"session_rpe": 8, "not_recorded": False, "pending_devices": ["watch-1"]},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, done

    status, refused = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/execution", method="POST",
        payload={
            "event_id": str(uuid.uuid4()),
            "change": "addition",
            "after_item_index": started["plan"]["items"][0].get("order_index", 0),
            "exercise_id": "face_pull",
            "reps_low": 12,
            "reps_high": 12,
            "rir_target": 2,
        },
        token=token, key=uuid.uuid4().hex,
    )

    assert status == 409, refused
    assert refused["code"] == "reconciliation_window_closed"
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_event "
        "WHERE workout_id = ? AND event_type = 'late_rejected' "
        "AND json_extract(payload_json, '$.exercise_id') = 'face_pull'",
        (workout_id,),
    )) == 1

def _wait_for_bundle(ios, token, *, timeout=40.0):
    """Poll while the background build runs; 503 with a retry hint is the wait state."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        status, body = _request(
            ios["base"], "/api/ios/v1/reference-bundle", token=token
        )
        if status == 200:
            return body
        assert status == 503, body
        assert body["code"] in {"bundle_building", "bundle_unavailable"}, body
        time.sleep(0.2)
    raise AssertionError("the reference bundle did not become available")


def _small_taxonomy(monkeypatch, count=2):
    """The real builder is slow across the taxonomy; two exercises exercise the same path."""
    real = exercises.taxonomy()
    subset = {key: real.entities[key] for key in list(real.entities)[:count]}

    class _Taxonomy:
        entities = subset

        def __getattr__(self, name):
            return getattr(real, name)

    monkeypatch.setattr(exercises, "taxonomy", lambda: _Taxonomy())
    return subset


def test_the_reference_bundle_is_one_download(ios, monkeypatch):
    """P0c: one request, keyed by a server identity, rebuilt per entry."""
    code = _mint(ios["path"])
    status, paired = _pair(ios["base"], code)
    assert status == 200, paired
    token = paired["token"]
    assert paired["server_id"]

    status, bootstrap = _request(ios["base"], "/api/ios/v1/bootstrap", token=token)
    assert status == 200, bootstrap
    assert bootstrap["server_id"] == paired["server_id"]

    # Issue and start with the real taxonomy: the resolver needs all of it.
    status, state = _issue(ios, token)
    assert status == 200, state
    status, started = _start(ios, token, state["issued_plan_id"])
    assert status == 200, started
    workout_id = started["workout_id"]
    # From here the bundle only has to prove the path; the full taxonomy takes ~50 s to build.
    subset = _small_taxonomy(monkeypatch)
    trained = sorted(subset)[0]

    def log_set(set_index, exercise_id=None):
        status, logged = _request(
            ios["base"], f"/api/ios/v1/workouts/{workout_id}/sets", method="POST",
            payload={"exercise_id": exercise_id or trained, "load_kg": 100.0, "reps": 3,
                     "rir": 2, "set_index": set_index},
            token=token, key=uuid.uuid4().hex,
        )
        assert status == 200, logged

    log_set(1)

    bundle = _wait_for_bundle(ios, token)
    assert bundle["bundle_version"] == "reference-bundle/v1"
    assert bundle["server_id"] == paired["server_id"]
    assert set(bundle["entries"]) == set(subset)
    for exercise_id, entry in bundle["entries"].items():
        assert entry["detail"]["exercise"]["id"] == exercise_id
        assert entry["history"]["exercise_id"] == exercise_id
        assert len(entry["history"]["sessions"]) <= 5
    service = ios["server"].reference_bundle
    assert service.last_rebuilt == len(subset), "the first build assembles every entry"

    status, again = _request(ios["base"], "/api/ios/v1/reference-bundle", token=token)
    assert status == 200, again
    assert again["as_of"] == bundle["as_of"]
    assert service.last_rebuilt == len(subset), "a cached read rebuilds nothing"

    kept = sorted(subset)[1]
    log_set(2)

    # The data under the bundle changed, so a conditional read of the held bundle must not be
    # told 304: that would leave the phone on an old copy with nothing prompting a refresh.
    status, _, _ = _request_full(
        ios["base"], "/api/ios/v1/reference-bundle", token=token,
        headers={"If-None-Match": chr(34) + bundle["as_of"] + chr(34)},
    )
    assert status != 304, "a stale bundle is never reported as unchanged"
    deadline = time.time() + 40
    rebuilt = bundle
    while time.time() < deadline:
        status, candidate = _request(
            ios["base"], "/api/ios/v1/reference-bundle", token=token
        )
        if status == 200 and service.last_rebuilt == 1:
            rebuilt = candidate
            break
        time.sleep(0.2)
    assert service.last_rebuilt == 1, "only the trained exercise's entry is rebuilt"
    assert rebuilt["entries"][kept] == bundle["entries"][kept]

    # A conditional read of the bundle the phone already holds costs no body.
    status, _, headers = _request_full(
        ios["base"], "/api/ios/v1/reference-bundle", token=token,
        headers={"If-None-Match": chr(34) + rebuilt["as_of"] + chr(34)},
    )
    assert status == 304, status
    assert headers.get("ETag") == chr(34) + rebuilt["as_of"] + chr(34)

    # A delta carries only the entry that changed since the older bundle.
    since = urllib.parse.quote(bundle["as_of"], safe="")
    status, delta = _request(
        ios["base"], f"/api/ios/v1/reference-bundle?since={since}", token=token,
    )
    assert status == 200, delta
    assert delta["delta"] is True
    assert set(delta["entries"]) == {trained}
    assert delta["removed"] == []

    # The delta names the bundle it was built from, so the token it hands back is one the
    # server already remembers. A fresh timestamp was not, and the phone's next request then
    # fell back to the whole library (2026-12-16 review).
    assert delta["as_of"] == rebuilt["as_of"]

    # That token is also the served bundle's ETag, so an unchanged bundle after a delta is a
    # 304 rather than a second full download.
    status, _, _ = _request_full(
        ios["base"], "/api/ios/v1/reference-bundle", token=token,
        headers={"If-None-Match": chr(34) + delta["as_of"] + chr(34)},
    )
    assert status == 304, status

    # A second change, then a second delta from the first delta's own token: the baseline must
    # still resolve, or every other refresh re-downloads the library.
    log_set(3, kept)
    deadline = time.time() + 40
    second = rebuilt
    while time.time() < deadline:
        status, candidate = _request(
            ios["base"], "/api/ios/v1/reference-bundle", token=token
        )
        if status == 200 and candidate["as_of"] != rebuilt["as_of"]:
            second = candidate
            break
        time.sleep(0.2)
    assert second["as_of"] != rebuilt["as_of"], "the second change rebuilt the bundle"

    since = urllib.parse.quote(delta["as_of"], safe="")
    status, second_delta = _request(
        ios["base"], f"/api/ios/v1/reference-bundle?since={since}", token=token,
    )
    assert status == 200, second_delta
    assert second_delta["delta"] is True, "the delta's as_of is a reusable baseline"
    assert set(second_delta["entries"]) == {kept}
    assert second_delta["as_of"] == second["as_of"]


def test_the_reference_bundle_requires_a_token(ios):
    status, body = _request(ios["base"], "/api/ios/v1/reference-bundle")
    assert status == 401, body

def test_the_reference_digest_tracks_the_exercise_definitions(tmp_path, monkeypatch):
    """An added or edited exercise must change what the bundle watches.

    The prescribe configuration bundle does not contain the taxonomy, so a digest of that bundle
    alone would never notice a new exercise and the phone would keep the old library forever.
    """
    base = tmp_path / "taxonomy.yaml"
    base.write_text("version: '1'\nentities: {}\n")
    overrides = tmp_path / "overrides.yaml"
    overrides.write_text("version: '1'\nentities: {}\n")
    monkeypatch.setattr(paths, "taxonomy_yaml", lambda: base)
    monkeypatch.setattr(paths, "exercise_overrides_yaml", lambda: overrides)

    before = web_server._reference_data_digest()
    base.write_text("version: '1'\nentities:\n  a_new_exercise:\n    display: New\n")

    assert web_server._reference_data_digest() != before


def test_the_taxonomy_reloads_when_its_file_changes(tmp_path, monkeypatch):
    """The cached taxonomy must not hide an edited definition until a restart."""
    import os
    import shutil

    base = tmp_path / "taxonomy.yaml"
    shutil.copy(paths.taxonomy_yaml(), base)
    overrides = tmp_path / "overrides.yaml"
    if Path(paths.exercise_overrides_yaml()).exists():
        shutil.copy(paths.exercise_overrides_yaml(), overrides)
    else:
        overrides.write_text("version: '1'\nentities: {}\n")
    monkeypatch.setattr(paths, "taxonomy_yaml", lambda: base)
    monkeypatch.setattr(paths, "exercise_overrides_yaml", lambda: overrides)
    monkeypatch.setattr(exercises, "_TAXONOMY_CACHE", {})
    exercises.reload_taxonomy()

    first = exercises.taxonomy()
    later = time.time() + 5
    os.utime(base, (later, later))
    second = exercises.taxonomy()

    assert second is not first, "a changed stamp reloads the definition"
    assert second.version == first.version


def test_the_batched_e1rm_series_matches_the_single_route(ios):
    """The bundle preloads the allowed sessions; the series must not change with it."""
    from strength_coach.features import strength_trend
    from strength_coach.web import exercise_reference

    store = db.Store(ios["path"])
    try:
        conn = store.connection
        today = datetime.date.fromisoformat(ios["today"])
        start = (today - datetime.timedelta(days=365)).isoformat()
        allowed = strength_trend.allowed_session_ids(
            conn, start, ios["today"], include_deloads=False
        )
        for exercise_id in sorted(exercises.taxonomy().entities)[:3]:
            plain = exercise_reference.detail(conn, exercise_id)
            batched = exercise_reference.detail(conn, exercise_id, session_ids=allowed)
            assert batched == plain, "a preloaded session list gives the same series"
    finally:
        store.close()


def test_exercise_setup_note_round_trip_and_replay(ios):
    """A setup note is shared through the detail route and idempotent on replay."""
    token, _ = _paired(ios)
    path = "/api/ios/v1/exercises/competition_squat/note"
    key = uuid.uuid4().hex
    payload = {"note": "  rack pin 7, seat height 3  "}
    status, saved, _ = _request_full(
        ios["base"], path, method="POST", payload=payload, token=token, key=key
    )
    assert status == 200, saved
    assert saved["exercise_id"] == "competition_squat"
    assert saved["note"] == "rack pin 7, seat height 3"
    assert saved["updated_at"]

    status, detail = _request(
        ios["base"], "/api/ios/v1/exercises/competition_squat", token=token
    )
    assert status == 200
    assert detail["note"] == "rack pin 7, seat height 3"

    status, replayed, headers = _request_full(
        ios["base"], path, method="POST", payload=payload, token=token, key=key
    )
    assert status == 200
    assert replayed == saved
    assert headers.get(ios_workflow.RECEIPT_REPLAY_HEADER) == "true"

    status, cleared, _ = _request_full(
        ios["base"], path, method="POST", payload={"note": ""},
        token=token, key=uuid.uuid4().hex,
    )
    assert status == 200
    assert cleared["note"] == ""
    assert cleared["updated_at"] is None
    status, detail = _request(
        ios["base"], "/api/ios/v1/exercises/competition_squat", token=token
    )
    assert status == 200
    assert detail["note"] == ""


def test_exercise_note_route_validates_and_requires_auth(ios):
    token, _ = _paired(ios)
    path = "/api/ios/v1/exercises/competition_squat/note"
    status, body = _request(
        ios["base"], path, method="POST", payload={"note": "x"},
        key=uuid.uuid4().hex,
    )
    assert status == 401

    cases = [
        ({}, "note is required", "required"),
        ({"note": 4}, "note must be a string", None),
        ({"note": "x" * 2001}, "at most 2000", None),
        ({"note": "x", "extra": 1}, "unknown field", None),
    ]
    for payload, message, field_value in cases:
        status, body = _request(
            ios["base"], path, method="POST", payload=payload,
            token=token, key=uuid.uuid4().hex,
        )
        assert status == 400, (payload, body)
        assert message in body["error"], body
        if field_value is not None:
            assert body["fields"]["note"] == field_value

    status, body = _request(
        ios["base"], "/api/ios/v1/exercises/not_an_exercise/note", method="POST",
        payload={"note": "x"}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 404
    assert body["code"] == "exercise_not_found"


def test_execution_event_dedup_uses_instants_and_timeline_orders_offsets(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, started = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, started
    workout_id = started["workout_id"]

    # Keep the test timestamps inside the workout and far enough in the past to
    # avoid depending on test-runner scheduling.
    base = datetime.datetime.now(datetime.UTC).replace(microsecond=0)
    workout_start = base - datetime.timedelta(hours=3)
    store = db.Store(ios["path"])
    try:
        store.connection.execute(
            "UPDATE workout_session SET started_at = ? WHERE workout_id = ?",
            (workout_start.isoformat(), workout_id),
        )
        store.connection.commit()
    finally:
        store.close()

    event_id = str(uuid.uuid4())
    earlier = base - datetime.timedelta(minutes=30)
    later = base - datetime.timedelta(minutes=20)
    event = {
        "event_id": event_id,
        "event_type": "workout_paused",
        "occurred_at": later.isoformat(),
        "payload": {"reason": "test"},
    }
    status, accepted = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/execution-events",
        method="POST", payload={"events": [event]}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, accepted

    # Same instant, different ISO-8601 representation: it is a duplicate, not a
    # conflicting event identity.
    replay = {**event, "occurred_at": later.isoformat().replace("+00:00", "Z")}
    status, duplicate = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/execution-events",
        method="POST", payload={"events": [replay]}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, duplicate
    assert duplicate["duplicates"] == [event_id]

    # Lexical order can disagree with instant order when offsets differ: the
    # earlier instant has the larger wall-clock hour because it is expressed at +01.
    ids = [str(uuid.uuid4()), str(uuid.uuid4())]
    earlier_instant = base - datetime.timedelta(minutes=30)
    later_instant = base - datetime.timedelta(minutes=25)
    plus_one = datetime.timezone(datetime.timedelta(hours=1))
    events = [
        {"event_id": ids[0], "event_type": "workout_resumed",
         "occurred_at": earlier_instant.astimezone(plus_one).isoformat()},
        {"event_id": ids[1], "event_type": "workout_paused",
         "occurred_at": later_instant.isoformat()},
    ]
    status, inserted = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/execution-events",
        method="POST", payload={"events": events}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, inserted
    status, analytics = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/execution", token=token,
    )
    assert status == 200, analytics
    ordered_ids = [item["event_id"] for item in analytics["events"]]
    assert ordered_ids.index(ids[1]) < ordered_ids.index(ids[0])

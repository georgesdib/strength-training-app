"""Issue #40 edge-contract fixtures, pinned from the portfolio canonical copy."""

# The shared HTTP fixture is intentionally imported from test_ios_workflow.
# ruff: noqa: F401, F811

from __future__ import annotations

import json
import uuid
from pathlib import Path

# Reuse the live threaded-server fixture and request helpers from the iOS workflow suite.
from test_ios_workflow import _issue, _paired, _request, _request_full, _scalar, _start, ios

from strength_coach.store import db, ios_devices

FIXTURE = json.loads(
    (Path(__file__).parent / "fixtures" / "ios-edge-contract-fixtures.json").read_text(
        encoding="utf-8"
    )
)
CASES = FIXTURE["cases"]
PRESERVED = "X-Preserved-Pairing"


def test_device_revoked_envelope_matches_the_shared_fixture(ios):
    token, device = _paired(ios)
    store = db.Store(ios["path"])
    try:
        ios_devices.revoke_device(store.connection, device["device_id"])
    finally:
        store.close()
    expected = CASES["device_revoked"]

    status, body = _request(ios["base"], "/api/ios/v1/bootstrap", token=token)

    assert status == expected["status"]
    assert body == expected["body"]


def test_preserved_pairing_unknown_envelope_matches_the_shared_fixture(ios):
    token, _ = _paired(ios)
    expected = CASES["preserved_pairing_unknown"]

    status, body, _headers = _request_full(
        ios["base"], "/api/ios/v1/workouts", method="POST",
        payload={"issued_plan_id": "missing"}, token=token,
        key=uuid.uuid4().hex, headers={PRESERVED: "not-a-known-pairing"},
    )

    assert status == expected["status"]
    assert body == expected["body"]


def test_idempotency_key_invalid_envelope_matches_the_shared_fixture(ios):
    token, _ = _paired(ios)
    expected = CASES["idempotency_key_invalid"]

    status, body = _request(
        ios["base"], "/api/ios/v1/workouts", method="POST", payload={},
        token=token, key="not-a-uuid",
    )

    assert status == expected["status"]
    assert body == expected["body"]


def test_plan_consumed_refusal_carries_the_fixture_details(ios):
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    status, done = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout['workout_id']}/complete",
        method="POST", payload={"session_rpe": 7}, token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, done
    expected = CASES["plan_consumed"]

    status, refused = _start(ios, token, issued["issued_plan_id"])

    assert status == expected["status"]
    assert refused["code"] == expected["code"]
    for field in expected["detailsRequired"]:
        assert field in refused["details"]
    assert refused["details"]["workout_id"] == workout["workout_id"]
    assert refused["details"]["status"] == "completed"


def test_finish_double_completion_matches_the_shared_fixture(ios):
    case = CASES["finish_double_completion"]
    expected = case["expected"]
    token, _ = _paired(ios)
    status, issued = _issue(ios, token)
    assert status == 200, issued
    status, workout = _start(ios, token, issued["issued_plan_id"])
    assert status == 200, workout
    workout_id = workout["workout_id"]

    status, first = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete",
        method="POST", payload=case["first_finish_request"], token=token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, first
    status, second = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete",
        method="POST", payload=case["second_finish_request"], token=token,
        key=uuid.uuid4().hex,
    )
    assert status == expected["status"], second
    assert second["session_rpe"] == expected["session_rpe"]
    assert _scalar(
        ios["path"], "SELECT notes FROM workout_session WHERE workout_id = ?",
        (workout_id,),
    ) == expected["notes"]
    assert _scalar(
        ios["path"],
        "SELECT productivity FROM session_feedback WHERE session_id = ? "
        "ORDER BY rowid DESC LIMIT 1",
        (workout_id,),
    ) == expected["productivity"]
    status, summary = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/summary", token=token,
    )
    assert status == 200, summary
    reconciliation = summary["summary"]["reconciliation"]
    assert reconciliation["state"] == expected["reconciliation_state"]
    assert (
        reconciliation["pending_devices"] == expected["reconciliation_pending_devices"]
    )
    assert _scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_event WHERE workout_id = ? "
        "AND event_type = 'end'",
        (workout_id,),
    ) == expected["end_event_count"]
    assert _scalar(
        ios["path"], "SELECT COUNT(*) FROM session WHERE session_id = ?",
        (workout_id,),
    ) == expected["session_count"]

"""Manual recovery of a refused issued plan (strength-app#6).

The athlete trained from a plan the server refused to start; recovery records the
performed work as a real completed session without consuming or mutating the plan
row, and without any adherence claim against the refused prescription.
"""

# The shared HTTP fixture and helpers are intentionally imported from test_ios_workflow.
# ruff: noqa: F401, F811

from __future__ import annotations

import datetime
import json
import shutil
import sqlite3
import uuid

import pytest
from test_ios_workflow import (
    _mint,
    _pair,
    _paired,
    _request,
    _request_full,
    _row,
    _scalar,
    ios,
)

from strength_coach import history, ios_config, plan_validity, workout
from strength_coach.features import adherence_analytics, observations
from strength_coach.store import db, ios_devices, ios_workflow, queries

ROUTE = "/api/ios/v1/workouts/manual-recovery"
PRESERVED = "X-Preserved-Pairing"


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _iso(value: datetime.datetime) -> str:
    return value.astimezone(datetime.UTC).isoformat(timespec="seconds")


def _today() -> str:
    return plan_validity.london_today().isoformat()


def _insert_plan(ios, pairing_device_id, **overrides):
    """Insert one issued-plan row directly; returns (issued_plan_id, execution_id)."""
    now = _now()
    row = {
        "issued_plan_id": str(uuid.uuid4()),
        "execution_id": str(uuid.uuid4()),
        "device_id": pairing_device_id,
        "pairing_device_id": pairing_device_id,
        "status": "ready",
        "requested_session_type": "auto",
        "session_type": "squat",
        "settings_json": "{}",
        "build_inputs_json": "{}",
        "prescription_id": None,
        "for_date": _today(),
        "plan_json": json.dumps({
            "session_type": "squat",
            "items": [{"exercise_id": "competition_squat", "order_index": 0,
                       "sets": 3, "reps_low": 3, "reps_high": 5, "rir_target": 2,
                       "load_kg": 140.0}],
            "issues": [],
        }),
        "readiness_json": "{}",
        "created_at": _iso(now - datetime.timedelta(hours=2)),
        "request_expires_at": _iso(now + datetime.timedelta(hours=2)),
        "plan_expires_at": _iso(now + datetime.timedelta(hours=2)),
        "consumed_at": None,
        "superseded_at": None,
        "workout_id": None,
        "error_code": None,
        "error_message": None,
        "validity_fingerprint": None,
        "plan_origin": "requested",
    }
    valid_fingerprint = overrides.pop("valid_fingerprint", False)
    row.update(overrides)
    store = db.Store(ios["path"])
    try:
        if valid_fingerprint:
            row["validity_fingerprint"] = plan_validity.fingerprint(
                store.connection, row["for_date"]
            )
        columns = ", ".join(row)
        marks = ", ".join("?" for _ in row)
        store.connection.execute(
            f"INSERT INTO ios_issued_plan ({columns}) VALUES ({marks})",
            tuple(row.values()),
        )
        store.connection.commit()
    finally:
        store.close()
    return row["issued_plan_id"], row["execution_id"]


def _insert_dummy_workout(ios, workout_id, *, session_type="squat"):
    store = db.Store(ios["path"])
    try:
        store.connection.execute(
            "INSERT INTO workout_session (workout_id, for_date, session_type, "
            "status, plan_json, readiness_json, started_at, ended_at) "
            "VALUES (?, ?, ?, 'completed', ?, '{}', ?, ?)",
            (
                workout_id, _today(), session_type,
                json.dumps({"items": [{"exercise_id": "competition_squat",
                                       "order_index": 0}]}),
                _iso(_now() - datetime.timedelta(hours=2)),
                _iso(_now() - datetime.timedelta(hours=1)),
            ),
        )
        store.connection.commit()
    finally:
        store.close()


def _payload(issued_plan_id, execution_id, refusal_code, **overrides):
    now = _now()
    payload = {
        "issued_plan_id": issued_plan_id,
        "execution_id": execution_id,
        "refusal_code": refusal_code,
        "started_at": _iso(now - datetime.timedelta(minutes=50)),
        "ended_at": _iso(now - datetime.timedelta(minutes=5)),
        "session_type": "squat",
        "for_date": _today(),
        "duration_min": 45,
        "session_rpe": 7,
        "not_recorded": False,
        "notes": "trained anyway",
        "source_operation_ids": [str(uuid.uuid4())],
        "sets": [{
            "exercise_id": "competition_squat",
            "load_kg": 140.0,
            "reps": 3,
            "rir": 2,
            "set_index": 1,
            "performed_at": _iso(now - datetime.timedelta(minutes=40)),
            "plan_item_index": 0,
            "source_operation_id": str(uuid.uuid4()),
        }],
        "form_ratings": [{
            "exercise_id": "competition_squat", "rating": 4, "note": "solid",
        }],
        "execution_events": [],
        "execution_changes": [],
    }
    payload.update(overrides)
    return payload


def _recover(ios, token, payload, *, key=None, headers=None):
    return _request_full(
        ios["base"], ROUTE, method="POST", payload=payload, token=token,
        key=key or uuid.uuid4().hex, headers=headers,
    )


def _plan_row(ios, issued_plan_id):
    return _row(
        ios["path"],
        "SELECT * FROM ios_issued_plan WHERE issued_plan_id = ?",
        (issued_plan_id,),
    )


def _assert_recovered(ios, body, *, issued_plan_id, execution_id, refusal_code,
                      plan_row_found=True):
    assert body["status"] == "completed", body
    assert body["provenance"] == "manual_recovery"
    assert body["already_recovered"] is False
    assert body["workout_id"] != execution_id
    assert body["recovered_from"] == {
        "issued_plan_id": issued_plan_id,
        "execution_id": execution_id,
        "refusal_code": refusal_code,
        "plan_row_found": plan_row_found,
    }
    assert body["adherence"]["status"] == "unavailable"
    assert body["adherence"]["reason"] == "manual_recovery"
    assert body["prescription_id"] is None
    assert body["plan"] == {"items": []}
    session = _row(
        ios["path"], "SELECT * FROM session WHERE session_id = ?",
        (body["workout_id"],),
    )
    assert session is not None
    assert session["source"] == "manual_recovery"
    assert "manual_recovery" in json.loads(session["flags"])
    assert session["session_type"] == body["session_type"]
    return session


# --- each refusal class -------------------------------------------------------


def test_recovery_plan_expired(ios):
    token, device = _paired(ios)
    now = _now()
    issued, execution = _insert_plan(
        ios, device["device_id"],
        created_at=_iso(now - datetime.timedelta(hours=4)),
        plan_expires_at=_iso(now - datetime.timedelta(hours=1)),
        request_expires_at=_iso(now - datetime.timedelta(hours=1)),
    )
    before = _plan_row(ios, issued)
    status, body, _ = _recover(
        ios, token, _payload(issued, execution, "plan_expired")
    )
    assert status == 201, body
    _assert_recovered(
        ios, body, issued_plan_id=issued, execution_id=execution,
        refusal_code="plan_expired",
    )
    # The original plan row is never mutated: not consumed, not bound, not superseded.
    assert _plan_row(ios, issued) == before
    assert body["owner_device_id"] == device["device_id"]
    # Plan attribution is stripped from stored sets, kept only in the audit event.
    assert body["sets"][0]["prescription_item_index"] is None
    assert body["sets"][0]["plan_item_index"] is None
    audit = json.loads(_scalar(
        ios["path"],
        "SELECT payload_json FROM workout_event WHERE workout_id = ? "
        "AND event_type = 'manual_recovery'",
        (body["workout_id"],),
    ))
    assert audit["refusal_code"] == "plan_expired"
    assert audit["server_reasons"] == ["plan_expired"]
    assert audit["plan_row_found"] is True
    assert audit["stripped_plan_attributions"][0]["plan_item_index"] == 0
    assert audit["source_operation_ids"]


def test_recovery_plan_superseded_and_invalidated(ios):
    token, device = _paired(ios)
    issued, execution = _insert_plan(
        ios, device["device_id"],
        superseded_at=_iso(_now() - datetime.timedelta(minutes=10)),
    )
    before = _plan_row(ios, issued)
    status, body, _ = _recover(
        ios, token, _payload(issued, execution, "plan_superseded")
    )
    assert status == 201, body
    _assert_recovered(
        ios, body, issued_plan_id=issued, execution_id=execution,
        refusal_code="plan_superseded",
    )
    assert _plan_row(ios, issued) == before

    # Invalidated by a fingerprint mismatch: eligible, and the read-only compare
    # does not supersede the row.
    issued2, execution2 = _insert_plan(
        ios, device["device_id"], validity_fingerprint="stale-fingerprint",
    )
    before2 = _plan_row(ios, issued2)
    status, body2, _ = _recover(
        ios, token, _payload(issued2, execution2, "plan_superseded")
    )
    assert status == 201, body2
    assert _plan_row(ios, issued2) == before2
    assert _plan_row(ios, issued2)["superseded_at"] is None


def test_recovery_plan_not_found_with_captured_identity(ios):
    token, _device = _paired(ios)
    issued, execution = str(uuid.uuid4()), str(uuid.uuid4())
    payload = _payload(issued, execution, "plan_not_found")
    del payload["for_date"]  # derived from started_at in Europe/London
    status, body, _ = _recover(ios, token, payload)
    assert status == 201, body
    _assert_recovered(
        ios, body, issued_plan_id=issued, execution_id=execution,
        refusal_code="plan_not_found", plan_row_found=False,
    )
    expected_for_date = (
        datetime.datetime.fromisoformat(payload["started_at"])
        .astimezone(plan_validity.LONDON)
        .date()
        .isoformat()
    )
    assert body["for_date"] == expected_for_date
    assert body["session_type"] == "squat"

    # Unknown captured type is valid and counts as training with no rotation family.
    issued2, execution2 = str(uuid.uuid4()), str(uuid.uuid4())
    status, body2, _ = _recover(
        ios, token,
        _payload(issued2, execution2, "plan_not_found",
                 session_type="unknown", sets=[], form_ratings=[]),
    )
    assert status == 201, body2
    assert body2["session_type"] == "unknown"
    assert body2["sets"] == []

    # A missing row with any other refusal is a plain 404.
    status, refused, _ = _recover(
        ios, token,
        _payload(str(uuid.uuid4()), str(uuid.uuid4()), "plan_expired"),
    )
    assert status == 404, refused
    assert refused["code"] == "plan_not_found"


def test_recovery_plan_not_executable_records_veto_without_blocking(ios):
    token, device = _paired(ios)
    plan = {
        "session_type": "squat",
        "items": [{"exercise_id": "competition_squat", "order_index": 0}],
        "issues": ["CONSTRAINT_VETO:competition_squat:hard_exclude constraint 1"],
    }
    issued, execution = _insert_plan(
        ios, device["device_id"], plan_json=json.dumps(plan),
        valid_fingerprint=True,
    )
    status, body, _ = _recover(
        ios, token, _payload(issued, execution, "plan_not_executable")
    )
    assert status == 201, body
    _assert_recovered(
        ios, body, issued_plan_id=issued, execution_id=execution,
        refusal_code="plan_not_executable",
    )
    audit = json.loads(_scalar(
        ios["path"],
        "SELECT payload_json FROM workout_event WHERE workout_id = ? "
        "AND event_type = 'manual_recovery'",
        (body["workout_id"],),
    ))
    assert audit["constraint_veto_issues"]
    assert "plan_not_executable" in audit["server_reasons"]


def test_recovery_plan_not_bindable(ios):
    token, device = _paired(ios)
    issued, _row_execution = _insert_plan(
        ios, device["device_id"], execution_id=None,
    )
    execution = str(uuid.uuid4())
    status, body, _ = _recover(
        ios, token, _payload(issued, execution, "plan_not_bindable")
    )
    assert status == 201, body
    _assert_recovered(
        ios, body, issued_plan_id=issued, execution_id=execution,
        refusal_code="plan_not_bindable",
    )
    # The row's execution_id stays unbound.
    assert _plan_row(ios, issued)["execution_id"] is None


def test_recovery_plan_consumed_by_other_workout(ios):
    token, device = _paired(ios)
    other_workout = str(uuid.uuid4())
    _insert_dummy_workout(ios, other_workout)
    issued, execution = _insert_plan(
        ios, device["device_id"],
        consumed_at=_iso(_now() - datetime.timedelta(hours=1)),
        workout_id=other_workout,
    )
    before = _plan_row(ios, issued)
    status, body, _ = _recover(
        ios, token, _payload(issued, execution, "plan_consumed")
    )
    assert status == 201, body
    _assert_recovered(
        ios, body, issued_plan_id=issued, execution_id=execution,
        refusal_code="plan_consumed",
    )
    assert _plan_row(ios, issued) == before


# --- refusals of recovery itself ----------------------------------------------


def test_recovery_refused_when_plan_still_startable(ios):
    token, device = _paired(ios)
    issued, execution = _insert_plan(
        ios, device["device_id"], valid_fingerprint=True,
    )
    status, body, _ = _recover(
        ios, token, _payload(issued, execution, "plan_expired")
    )
    assert status == 409, body
    assert body["code"] == "plan_still_startable"
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 0


def test_recovery_refused_when_consumed_by_same_execution(ios):
    token, device = _paired(ios)
    execution = str(uuid.uuid4())
    _insert_dummy_workout(ios, execution)
    issued, _ = _insert_plan(
        ios, device["device_id"], execution_id=execution,
        consumed_at=_iso(_now() - datetime.timedelta(hours=1)),
        workout_id=execution,
    )
    status, body, _ = _recover(
        ios, token, _payload(issued, execution, "plan_consumed")
    )
    assert status == 409, body
    assert body["code"] == "manual_recovery_already_recorded"
    assert body["details"]["workout_id"] == execution
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 1


def test_recovery_queued_and_failed_plans_are_not_eligible(ios):
    token, device = _paired(ios)
    issued, execution = _insert_plan(
        ios, device["device_id"], status="queued", session_type=None,
        plan_json=None, plan_expires_at=None,
    )
    status, body, _ = _recover(
        ios, token, _payload(issued, execution, "plan_superseded")
    )
    assert status == 409, body
    assert body["code"] == "plan_not_ready"

    issued2, execution2 = _insert_plan(
        ios, device["device_id"], status="error", session_type=None,
        plan_json=None, plan_expires_at=None,
        error_code="constraint_veto", error_message="forbidden",
        # Retired so the one-live-plan index allows both rows in one pairing;
        # the failed status still decides eligibility first.
        superseded_at=_iso(_now()),
    )
    status, body2, _ = _recover(
        ios, token, _payload(issued2, execution2, "plan_not_executable")
    )
    assert status == 410, body2
    assert body2["code"] == "plan_failed"


def test_recovery_execution_id_mismatch(ios):
    token, device = _paired(ios)
    issued, _execution = _insert_plan(
        ios, device["device_id"],
        superseded_at=_iso(_now() - datetime.timedelta(minutes=10)),
    )
    status, body, _ = _recover(
        ios, token,
        _payload(issued, str(uuid.uuid4()), "plan_superseded"),
    )
    assert status == 409, body
    assert body["code"] == "execution_id_mismatch"


def test_recovery_watch_token_is_forbidden(ios):
    token, _device = _paired(ios)
    status, watch = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST",
        payload={"label": "Watch"}, token=token,
    )
    assert status == 201, watch
    status, body, _ = _recover(
        ios, watch["token"],
        _payload(str(uuid.uuid4()), str(uuid.uuid4()), "plan_not_found"),
    )
    assert status == 403, body
    assert body["code"] == "watch_read_only"


def test_recovery_capability_and_mutation_switch(ios, monkeypatch):
    token, _device = _paired(ios)
    status, bootstrap = _request(
        ios["base"], "/api/ios/v1/bootstrap", token=token
    )
    assert status == 200, bootstrap
    assert bootstrap["capabilities"]["manual_recovery"] is True

    monkeypatch.setattr(
        "strength_coach.web.server.ios_config.load_config",
        lambda: ios_config.IOSConfig(
            mutations_enabled=False, receipt_retention_days=30,
            watch_enabled=True,
        ),
    )
    status, bootstrap = _request(
        ios["base"], "/api/ios/v1/bootstrap", token=token
    )
    assert bootstrap["capabilities"]["manual_recovery"] is False
    status, body, _ = _recover(
        ios, token,
        _payload(str(uuid.uuid4()), str(uuid.uuid4()), "plan_not_found"),
    )
    assert status == 503, body
    assert body["code"] == "ios_mutations_disabled"


# --- idempotency ----------------------------------------------------------------


def test_recovery_receipt_replay_duplicate_and_hash_conflict(ios):
    token, device = _paired(ios)
    issued, execution = _insert_plan(
        ios, device["device_id"],
        superseded_at=_iso(_now() - datetime.timedelta(minutes=10)),
    )
    payload = _payload(issued, execution, "plan_superseded")
    key = uuid.uuid4().hex
    status, body, headers = _recover(ios, token, payload, key=key)
    assert status == 201, body
    assert "Idempotent-Replay" not in headers

    # Same key, same body: the stored 201 receipt replays verbatim.
    status, replay, headers = _recover(ios, token, payload, key=key)
    assert status == 201, replay
    assert headers.get("Idempotent-Replay") == "true"
    assert replay["workout_id"] == body["workout_id"]
    assert replay["already_recovered"] is False

    # New key, same body: duplicate recovery returns the existing session as 200.
    status, duplicate, _ = _recover(ios, token, payload)
    assert status == 200, duplicate
    assert duplicate["workout_id"] == body["workout_id"]
    assert duplicate["already_recovered"] is True
    assert duplicate["recovered_from"]["refusal_code"] == "plan_superseded"
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_session "
        "WHERE provenance = 'manual_recovery'",
    )) == 1

    # New key, different content for the same execution: explicit conflict.
    changed = _payload(issued, execution, "plan_superseded", notes="different")
    status, conflict, _ = _recover(ios, token, changed)
    assert status == 409, conflict
    assert conflict["code"] == "manual_recovery_conflict"
    assert conflict["details"]["workout_id"] == body["workout_id"]


# --- preserved pairing ------------------------------------------------------------


def test_recovery_preserved_pairing_with_revoked_watch_origin(ios):
    old_token, old_device = _paired(ios)
    status, watch = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST",
        payload={"label": "Watch"}, token=old_token,
    )
    assert status == 201, watch
    watch_id = watch["device"]["device_id"]
    issued, execution = _insert_plan(
        ios, old_device["device_id"],
        superseded_at=_iso(_now() - datetime.timedelta(minutes=10)),
    )
    before = _plan_row(ios, issued)

    store = db.Store(ios["path"])
    try:
        ios_devices.revoke_device(store.connection, old_device["device_id"])
    finally:
        store.close()
    status, paired = _pair(ios["base"], _mint(ios["path"]), label="New iPhone")
    assert status == 200, paired
    new_token, new_device = paired["token"], paired["device"]

    payload = _payload(issued, execution, "plan_superseded")
    payload["sets"][0]["origin_device_id"] = watch_id
    # Without the header the old pairing's plan is not found and the revoked watch
    # origin is not the caller's: refused, nothing written.
    status, refused, _ = _recover(ios, new_token, payload)
    assert status in {403, 404}, refused
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 0

    status, body, _ = _recover(
        ios, new_token, payload,
        headers={PRESERVED: old_device["device_id"]},
    )
    assert status == 201, body
    _assert_recovered(
        ios, body, issued_plan_id=issued, execution_id=execution,
        refusal_code="plan_superseded",
    )
    assert body["owner_device_id"] == new_device["device_id"]
    assert body["sets"][0]["origin_device_id"] == watch_id
    assert _plan_row(ios, issued) == before
    audit = json.loads(_scalar(
        ios["path"],
        "SELECT payload_json FROM workout_event WHERE workout_id = ? "
        "AND event_type = 'manual_recovery'",
        (body["workout_id"],),
    ))
    assert audit["preserved_pairing"] == old_device["device_id"]
    assert audit["origin_device_ids"] == [watch_id]
    # Pairing resolution follows the recovered-from plan row.
    store = db.Store(ios["path"])
    try:
        assert ios_workflow.workout_plan_pairing(
            store.connection, body["workout_id"]
        ) == old_device["device_id"]
    finally:
        store.close()


# --- counting policy --------------------------------------------------------------


def test_recovery_counts_as_training_but_never_adherence(ios):
    token, device = _paired(ios)
    issued, execution = _insert_plan(
        ios, device["device_id"],
        superseded_at=_iso(_now() - datetime.timedelta(minutes=10)),
    )
    now = _now()
    event_id = str(uuid.uuid4())
    payload = _payload(
        issued, execution, "plan_superseded",
        pending_devices=["watch-pending"],
        execution_events=[{
            "event_id": event_id,
            "event_type": "set_completed",
            "occurred_at": _iso(now - datetime.timedelta(minutes=40)),
            "plan_item_index": 0,
            "local_set_id": "local-1",
            "payload": {"exercise_id": "competition_squat"},
        }],
        execution_changes=[{
            "event_id": str(uuid.uuid4()), "change": "addition",
            "exercise_id": "competition_squat",
        }],
    )
    status, body, _ = _recover(ios, token, payload)
    assert status == 201, body
    session = _assert_recovered(
        ios, body, issued_plan_id=issued, execution_id=execution,
        refusal_code="plan_superseded",
    )
    workout_id = body["workout_id"]
    assert session["set_count"] == 1
    assert session["working_set_count"] == 1
    assert session["tonnage_kg"] == pytest.approx(420.0)
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM clean_set WHERE session_id = ?", (workout_id,),
    )) == 1
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_execution_event WHERE event_id = ?",
        (event_id,),
    )) == 1
    audit = json.loads(_scalar(
        ios["path"],
        "SELECT payload_json FROM workout_event WHERE workout_id = ? "
        "AND event_type = 'manual_recovery'",
        (workout_id,),
    ))
    assert audit["execution_changes"][0]["change"] == "addition"

    store = db.Store(ios["path"])
    try:
        conn = store.connection
        # History sees the session; its adherence is unavailable, reason named.
        detail = history.detail(conn, workout_id)
        assert detail["source"] == "manual_recovery"
        assert detail["adherence"]["status"] == "unavailable"
        assert detail["adherence"]["reason"] == "manual_recovery"
        assert len(detail["sets"]) == 1
        # Summary likewise, and the reconciliation window opened for pending devices.
        summary = workout.summary(conn, workout_id, include_ratios=False)
        assert summary["adherence"]["reason"] == "manual_recovery"
        assert summary["reconciliation"]["state"] == "open"
        # Adherence analytics excludes it and says why.
        analytics = adherence_analytics.analytics(
            conn, {"from": _today(), "to": _today()}
        )
        assert analytics["coverage"]["workouts_manual_recovery"] == 1
        assert {
            item["workout_id"]: item["reason"]
            for item in analytics["coverage"]["excluded"]
        }[workout_id] == "manual_recovery"
        # Observations comparable sessions exclude it.
        _sessions, excluded = observations._comparable_sessions(
            conn, _today(), _today()
        )
        assert excluded.get("manual_recovery") == 1
        # Role-quality previous-plan reads never see the empty recovery snapshot.
        tomorrow = (
            datetime.date.fromisoformat(_today()) + datetime.timedelta(days=1)
        ).isoformat()
        assert queries.last_completed_workout(
            conn, session_type="squat", before_date=tomorrow
        ) is None
        assert queries.completed_workout_plans(
            conn, session_type="squat", before_date=tomorrow
        ) == []
    finally:
        store.close()


# --- validation and atomicity -------------------------------------------------------


def test_recovery_unknown_exercise_is_atomic(ios):
    token, device = _paired(ios)
    issued, execution = _insert_plan(
        ios, device["device_id"],
        superseded_at=_iso(_now() - datetime.timedelta(minutes=10)),
    )
    payload = _payload(issued, execution, "plan_superseded")
    payload["sets"].append({
        "exercise_id": "not_a_real_exercise", "load_kg": 10.0, "reps": 5,
        "rir": 2, "set_index": 1,
    })
    key = uuid.uuid4().hex
    status, body, _ = _recover(ios, token, payload, key=key)
    assert status == 400, body
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 0
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM session WHERE source = 'manual_recovery'",
    )) == 0

    # The failed attempt stored no receipt: the corrected payload reuses the key.
    payload["sets"] = payload["sets"][:1]
    status, body, _ = _recover(ios, token, payload, key=key)
    assert status == 201, body


def test_recovery_bounds_and_completion_rules(ios):
    token, _device = _paired(ios)
    base = _payload(
        str(uuid.uuid4()), str(uuid.uuid4()), "plan_not_found",
    )
    too_old = dict(base)
    too_old["started_at"] = _iso(_now() - datetime.timedelta(days=29))
    too_old["ended_at"] = _iso(_now() - datetime.timedelta(days=29, minutes=-45))
    status, body, _ = _recover(ios, token, too_old)
    assert status == 400, body
    assert "started_at" in body["fields"]

    future_end = dict(base)
    future_end["ended_at"] = _iso(_now() + datetime.timedelta(minutes=30))
    status, body, _ = _recover(ios, token, future_end)
    assert status == 400, body
    assert "ended_at" in body["fields"]

    both_rpe = dict(base)
    both_rpe["not_recorded"] = True
    status, body, _ = _recover(ios, token, both_rpe)
    assert status == 400, body
    assert body["code"] == "session_rpe_required"

    unknown_field = dict(base)
    unknown_field["plan"] = {"items": []}
    status, body, _ = _recover(ios, token, unknown_field)
    assert status == 400, body
    assert body["code"] == "unknown_field"
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 0


def test_recovery_zero_sets_never_loses_the_session(ios):
    token, device = _paired(ios)
    issued, execution = _insert_plan(
        ios, device["device_id"],
        superseded_at=_iso(_now() - datetime.timedelta(minutes=10)),
    )
    status, body, _ = _recover(
        ios, token,
        _payload(issued, execution, "plan_superseded",
                 sets=[], form_ratings=[], session_rpe=None,
                 not_recorded=True, duration_min=None),
    )
    assert status == 201, body
    session = _assert_recovered(
        ios, body, issued_plan_id=issued, execution_id=execution,
        refusal_code="plan_superseded",
    )
    assert session["set_count"] == 0


# --- migration 0097 -----------------------------------------------------------------


def test_migration_0097_preserves_rows_and_enforces_recovery_identity(tmp_path):
    partial = tmp_path / "migrations-before-0097"
    partial.mkdir()
    for path in sorted(db.MIGRATIONS_DIR.glob("*.sql")):
        if path.name >= "0097":
            continue
        shutil.copy2(path, partial / path.name)
    conn = db.connect(tmp_path / "coach.db")
    try:
        db.migrate(conn, partial)
        conn.execute(
            "INSERT INTO workout_session (workout_id, for_date, session_type, "
            "status, plan_json, readiness_json, started_at) "
            "VALUES ('existing-1', '2026-12-01', 'squat', 'completed', "
            "'{\"items\": []}', '{}', '2026-12-01T10:00:00+00:00')"
        )
        applied = db.migrate(conn)
        assert "0097" in applied
        row = conn.execute(
            "SELECT status, provenance, recovered_from_issued_plan_id, "
            "recovered_execution_id, recovery_payload_hash "
            "FROM workout_session WHERE workout_id = 'existing-1'"
        ).fetchone()
        assert tuple(row) == ("completed", "issued_plan", None, None, None)

        insert = (
            "INSERT INTO workout_session (workout_id, for_date, session_type, "
            "status, plan_json, readiness_json, started_at, provenance, "
            "recovered_from_issued_plan_id, recovered_execution_id, "
            "recovery_payload_hash) VALUES (?, '2026-12-02', 'squat', "
            "'completed', '{\"items\": []}', '{}', "
            "'2026-12-02T10:00:00+00:00', 'manual_recovery', 'gone-plan', "
            "'exec-1', 'hash-1')"
        )
        conn.execute(insert, ("recovered-1",))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, ("recovered-2",))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO workout_session (workout_id, for_date, status, "
                "plan_json, readiness_json, started_at, provenance) "
                "VALUES ('bad-1', '2026-12-02', 'completed', "
                "'{\"items\": []}', '{}', '2026-12-02T10:00:00+00:00', 'other')"
            )
    finally:
        conn.close()

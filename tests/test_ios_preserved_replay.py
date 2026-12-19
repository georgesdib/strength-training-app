"""WP1: preserved replay across a credential wipe (portfolio plan §4.3).

A preserved replay names the old phone pairing in the optional `X-Preserved-Pairing` header
(outside the JSON body, so request hashes stay stable). Every test here exercises both the
accepted preserved path and the unchanged strict path without the header.
"""

# The shared HTTP fixture and helpers are intentionally imported from test_ios_workflow.
# ruff: noqa: F401, F811

from __future__ import annotations

import datetime
import uuid

from test_ios_workflow import (
    _add_set,
    _first_item,
    _issue,
    _mint,
    _pair,
    _paired,
    _request,
    _request_full,
    _row,
    _scalar,
    _start,
    ios,
)

from strength_coach import ios_config
from strength_coach.store import db, ios_devices

PRESERVED = "X-Preserved-Pairing"


def _enabled(monkeypatch):
    monkeypatch.setattr(
        "strength_coach.web.server.ios_config.load_config",
        lambda: ios_config.IOSConfig(
            mutations_enabled=True,
            issued_plan_ttl_seconds=14400,
            receipt_retention_days=30,
            watch_enabled=True,
        ),
    )


def _revoke(ios, device_id):
    store = db.Store(ios["path"])
    try:
        ios_devices.revoke_device(store.connection, device_id)
    finally:
        store.close()


def _pair_phone(ios, label="iPhone"):
    status, paired = _pair(ios["base"], _mint(ios["path"]), label=label)
    assert status == 200, paired
    return paired["token"], paired["device"]


def _repaired(ios, old_device_id, label="New iPhone"):
    """Revoke the old phone (and its watch) and pair a fresh phone."""
    _revoke(ios, old_device_id)
    return _pair_phone(ios, label=label)


def _mint_watch(ios, phone_token):
    status, body = _request(
        ios["base"], "/api/ios/v1/devices/watch", method="POST",
        payload={"label": "Watch"}, token=phone_token,
    )
    assert status == 201, body
    return body["token"], body["device"]["device_id"]


def _post_preserved(ios, path, *, token, key, pairing, payload):
    return _request_full(
        ios["base"], path, method="POST", payload=payload, token=token,
        key=key, headers={PRESERVED: pairing},
    )


def _start_preserved(ios, token, pairing, issued_plan_id, *, key=None, body=None):
    payload = body if body is not None else {"issued_plan_id": issued_plan_id}
    return _post_preserved(
        ios, "/api/ios/v1/workouts", token=token, key=key or uuid.uuid4().hex,
        pairing=pairing, payload=payload,
    )


def _set_payload(item, *, set_index=1, origin_device_id=None, **overrides):
    payload = {
        "exercise_id": item["exercise_id"],
        "load_kg": item.get("load_kg"),
        "reps": 3,
        "rir": 2,
        "velocity_mps": 0.62,
        "set_index": set_index,
    }
    if origin_device_id is not None:
        payload["origin_device_id"] = origin_device_id
    payload.update(overrides)
    return payload


def _add_set_preserved(ios, token, pairing, workout_id, item, *, key=None, **overrides):
    return _post_preserved(
        ios,
        f"/api/ios/v1/workouts/{workout_id}/sets",
        token=token,
        key=key or uuid.uuid4().hex,
        pairing=pairing,
        payload=_set_payload(item, **overrides),
    )


def _complete_payload():
    return {"session_rpe": 7, "duration_min": 45, "notes": "preserved finish"}


def test_preserved_start_needs_header_and_records_current_owner(ios, capsys):
    old_token, old_device = _paired(ios)
    status, plan = _issue(ios, old_token)
    assert status == 200, plan
    new_token, new_device = _repaired(ios, old_device["device_id"])
    plan_id = plan["issued_plan_id"]

    # Without the header the new pairing cannot see the old pairing's plan (strict unchanged).
    status, refused = _start(ios, new_token, plan_id)
    assert status == 404, refused
    assert refused["code"] == "plan_not_found"
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 0

    # The header is not a credential: the revoked old token still cannot authenticate.
    status, revoked, _headers = _start_preserved(
        ios, old_token, old_device["device_id"], plan_id
    )
    assert status == 403, revoked
    assert revoked["error"] == "device revoked"

    status, started, _headers = _start_preserved(
        ios, new_token, old_device["device_id"], plan_id
    )
    assert status == 200, started
    assert started["status"] == "in_progress"
    # Provenance: the plan keeps its original pairing; the current phone owns/commits it.
    assert started["owner_device_id"] == new_device["device_id"]
    assert _scalar(
        ios["path"],
        "SELECT pairing_device_id FROM ios_issued_plan WHERE issued_plan_id = ?",
        (plan_id,),
    ) == old_device["device_id"]
    assert _scalar(
        ios["path"],
        "SELECT owner_device_id FROM workout_session WHERE workout_id = ?",
        (started["workout_id"],),
    ) == new_device["device_id"]
    plan_row = _row(
        ios["path"],
        "SELECT consumed_at, superseded_at FROM ios_issued_plan WHERE issued_plan_id = ?",
        (plan_id,),
    )
    assert plan_row["consumed_at"] is not None
    assert plan_row["superseded_at"] is not None
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 1
    err = capsys.readouterr().err
    assert "iOS preserved replay" in err
    assert old_device["device_id"] in err
    assert new_device["device_id"] in err
    assert "outcome=committed" in err


def test_preserved_start_adopts_consumed_plan_for_its_execution(ios):
    old_token, old_device = _paired(ios)
    status, plan = _issue(ios, old_token)
    assert status == 200, plan
    status, started = _start(ios, old_token, plan["issued_plan_id"])
    assert status == 200, started
    status, completed = _request(
        ios["base"], f"/api/ios/v1/workouts/{started['workout_id']}/complete",
        method="POST", payload={"not_recorded": True}, token=old_token,
        key=uuid.uuid4().hex,
    )
    assert status == 200, completed
    new_token, _new_device = _repaired(ios, old_device["device_id"])

    # The same execution id adopts the consumed plan instead of reopening or duplicating it.
    status, adopted, _headers = _start_preserved(
        ios, new_token, old_device["device_id"], plan["issued_plan_id"],
        body={"issued_plan_id": plan["issued_plan_id"],
              "execution_id": plan["execution_id"]},
    )
    assert status == 200, adopted
    assert adopted["workout_id"] == started["workout_id"]
    assert adopted["status"] == "completed"
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 1

    # A start that names no execution cannot adopt a completed plan.
    status, refused, _headers = _start_preserved(
        ios, new_token, old_device["device_id"], plan["issued_plan_id"],
    )
    assert status == 410, refused
    assert refused["code"] == "plan_consumed"


def test_preserved_start_rejects_newer_superseded_and_expired_plans(ios):
    token, device = _paired(ios)
    status, first = _issue(ios, token)
    assert status == 200, first
    status, second = _issue(ios, token)
    assert status == 200, second

    # A second phone pairs while the first is active: the header cannot make an older plan
    # superseded by a newer request eligible.
    new_token, _new_device = _pair_phone(ios)
    status, refused, _headers = _start_preserved(
        ios, new_token, device["device_id"], first["issued_plan_id"]
    )
    assert status == 410, refused
    assert refused["code"] == "plan_superseded"

    # Revocation retires the live plan; that supersession is the one preserved replay accepts.
    _revoke(ios, device["device_id"])
    # Force the older plan's supersession timestamp to equal the revocation timestamp: it is
    # still rejected because a newer plan row exists, so a same-second tie cannot open it.
    store = db.Store(ios["path"])
    try:
        store.connection.execute(
            "UPDATE ios_issued_plan SET superseded_at = "
            "(SELECT revoked_at FROM ios_device WHERE device_id = ?) "
            "WHERE issued_plan_id = ?",
            (device["device_id"], first["issued_plan_id"]),
        )
        store.connection.commit()
    finally:
        store.close()
    status, refused, _headers = _start_preserved(
        ios, new_token, device["device_id"], first["issued_plan_id"]
    )
    assert status == 410, refused
    assert refused["code"] == "plan_superseded"

    status, started, _headers = _start_preserved(
        ios, new_token, device["device_id"], second["issued_plan_id"]
    )
    assert status == 200, started
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 1

    # An expired plan stays rejected even with the header.
    other_token, other_device = _paired(ios)
    status, expired = _issue(ios, other_token)
    assert status == 200, expired
    _revoke(ios, other_device["device_id"])
    third_token, _third_device = _pair_phone(ios, label="Third iPhone")
    store = db.Store(ios["path"])
    try:
        store.connection.execute(
            "UPDATE ios_issued_plan SET plan_expires_at = ? WHERE issued_plan_id = ?",
            ("2000-01-01T00:00:00+00:00", expired["issued_plan_id"]),
        )
        store.connection.commit()
    finally:
        store.close()
    status, refused, _headers = _start_preserved(
        ios, third_token, other_device["device_id"], expired["issued_plan_id"]
    )
    assert status == 410, refused
    assert refused["code"] == "plan_expired"


def test_unknown_preserved_pairing_is_rejected(ios, monkeypatch):
    _enabled(monkeypatch)
    token, _device = _paired(ios)
    _watch_token, watch_id = _mint_watch(ios, token)
    status, plan = _issue(ios, token)
    assert status == 200, plan

    status, refused, _headers = _start_preserved(
        ios, token, "not-a-pairing", plan["issued_plan_id"]
    )
    assert status == 400, refused
    assert refused["code"] == "preserved_pairing_unknown"
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 0

    # A watch is not a pairing.
    status, refused, _headers = _start_preserved(
        ios, token, watch_id, plan["issued_plan_id"]
    )
    assert status == 400, refused
    assert refused["code"] == "preserved_pairing_unknown"

    status, started = _start(ios, token, plan["issued_plan_id"])
    assert status == 200, started
    item = _first_item(plan["plan"])
    status, refused, _headers = _add_set_preserved(
        ios, token, "not-a-pairing", started["workout_id"], item
    )
    assert status == 400, refused
    assert refused["code"] == "preserved_pairing_unknown"
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (started["workout_id"],),
    )) == 0


def test_preserved_execution_origins_and_new_work_on_old_workout(ios, monkeypatch):
    _enabled(monkeypatch)
    old_token, old_device = _paired(ios)
    old_pairing = old_device["device_id"]
    _old_watch_token, old_watch_id = _mint_watch(ios, old_token)
    status, plan = _issue(ios, old_token)
    assert status == 200, plan
    status, started = _start(ios, old_token, plan["issued_plan_id"])
    assert status == 200, started
    workout_id = started["workout_id"]
    item = _first_item(started["plan"])

    new_token, new_device = _repaired(ios, old_pairing, label="Re-paired iPhone")
    _new_watch_token, new_watch_id = _mint_watch(ios, new_token)

    # Without the header the old revoked watch is unknown and a current-pairing origin is
    # outside the workout's pairing, exactly as before.
    status, refused = _add_set(
        ios, new_token, workout_id, item, set_index=1, origin_device_id=old_watch_id,
    )
    assert status == 400, refused
    assert refused["code"] == "origin_device_unknown"
    status, refused = _add_set(
        ios, new_token, workout_id, item, set_index=1, origin_device_id=new_watch_id,
    )
    assert status == 403, refused
    assert refused["code"] == "origin_not_in_pairing"
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (workout_id,),
    )) == 0

    # With the header, the preserved old pairing's revoked watch is a valid origin.
    status, added, _headers = _add_set_preserved(
        ios, new_token, old_pairing, workout_id, item,
        set_index=1, origin_device_id=old_watch_id,
    )
    assert status == 200, added
    assert added["sets"][-1]["origin_device_id"] == old_watch_id
    # New work recorded after re-pairing may originate from the current pairing's watch/phone.
    status, added, _headers = _add_set_preserved(
        ios, new_token, old_pairing, workout_id, item,
        set_index=2, origin_device_id=new_watch_id,
    )
    assert status == 200, added
    assert added["sets"][-1]["origin_device_id"] == new_watch_id
    status, added, _headers = _add_set_preserved(
        ios, new_token, old_pairing, workout_id, item,
        set_index=3, origin_device_id=new_device["device_id"],
    )
    assert status == 200, added
    assert added["sets"][-1]["origin_device_id"] == new_device["device_id"]

    # Telemetry is execution work too: the current pairing may commit it on the preserved
    # workout and the event names that committer; without the header the owner check holds.
    event_id = str(uuid.uuid4())
    events_payload = {"events": [{
        "event_id": event_id,
        "event_type": "exercise_started",
        "occurred_at": datetime.datetime.now(datetime.UTC).isoformat(),
        "plan_item_index": 0,
    }]}
    status, refused = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/execution-events",
        method="POST", payload=events_payload, token=new_token,
        key=uuid.uuid4().hex,
    )
    assert status == 404, refused
    status, accepted, _headers = _post_preserved(
        ios, f"/api/ios/v1/workouts/{workout_id}/execution-events",
        token=new_token, key=uuid.uuid4().hex, pairing=old_pairing,
        payload=events_payload,
    )
    assert status == 200, accepted
    assert accepted["accepted"] == [event_id]
    assert _scalar(
        ios["path"],
        "SELECT device_id FROM workout_execution_event WHERE event_id = ?",
        (event_id,),
    ) == new_device["device_id"]

    # A phone-authored plan change is likewise accepted on the preserved workout and records
    # the current phone as its committer.
    change_event_id = str(uuid.uuid4())
    status, changed, _headers = _post_preserved(
        ios, f"/api/ios/v1/workouts/{workout_id}/execution",
        token=new_token, key=uuid.uuid4().hex, pairing=old_pairing,
        payload={
            "event_id": change_event_id,
            "change": "addition",
            "after_item_index": 0,
            "exercise_id": "face_pull",
            "reps_low": 12,
            "reps_high": 12,
            "rir_target": 2,
        },
    )
    assert status == 200, changed
    assert changed["execution"]["additions"][0]["exercise_id"] == "face_pull"
    assert _scalar(
        ios["path"],
        "SELECT json_extract(payload_json, '$.device_id') FROM workout_event "
        "WHERE workout_id = ? AND event_type = 'addition'",
        (workout_id,),
    ) == new_device["device_id"]

    # Provenance keeps the original plan pairing and workout owner; sets retain their origins.
    assert _scalar(
        ios["path"],
        "SELECT pairing_device_id FROM ios_issued_plan WHERE workout_id = ?",
        (workout_id,),
    ) == old_pairing
    assert _scalar(
        ios["path"],
        "SELECT owner_device_id FROM workout_session WHERE workout_id = ?",
        (workout_id,),
    ) == old_pairing
    assert _scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (workout_id,),
    ) == 3


def test_preserved_header_does_not_bypass_watch_read_only(ios, monkeypatch):
    _enabled(monkeypatch)
    old_token, old_device = _paired(ios)
    old_pairing = old_device["device_id"]
    status, plan = _issue(ios, old_token)
    assert status == 200, plan
    status, started = _start(ios, old_token, plan["issued_plan_id"])
    assert status == 200, started
    workout_id = started["workout_id"]
    item = _first_item(started["plan"])

    new_token, _new_device = _repaired(ios, old_pairing)
    watch_token, watch_id = _mint_watch(ios, new_token)

    status, refused, _headers = _add_set_preserved(
        ios, watch_token, old_pairing, workout_id, item,
        origin_device_id=watch_id,
    )
    assert status == 403, refused
    assert refused["code"] == "watch_read_only"
    status, refused, _headers = _post_preserved(
        ios, f"/api/ios/v1/workouts/{workout_id}/complete",
        token=watch_token, key=uuid.uuid4().hex, pairing=old_pairing,
        payload={"not_recorded": True},
    )
    assert status == 403, refused
    assert refused["code"] == "watch_read_only"
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (workout_id,),
    )) == 0


def test_preserved_replay_suppresses_duplicates_across_repeated_repairing(ios):
    old_token, old_device = _paired(ios)
    old_pairing = old_device["device_id"]
    status, plan = _issue(ios, old_token)
    assert status == 200, plan
    workout_id = plan["execution_id"]
    item = _first_item(plan["plan"])

    start_key = uuid.uuid4().hex
    status, started = _start(ios, old_token, plan["issued_plan_id"], key=start_key)
    assert status == 200, started
    set_key = uuid.uuid4().hex
    status, added = _add_set(
        ios, old_token, workout_id, item, set_index=1, key=set_key,
        origin_device_id=old_pairing,
    )
    assert status == 200, added

    new_token, new_device = _repaired(ios, old_pairing, label="Second iPhone")

    # The same operation id and body resolve the receipt stored under the old pairing even
    # though the header was never part of the request body hash.
    status, replayed, headers = _start_preserved(
        ios, new_token, old_pairing, plan["issued_plan_id"], key=start_key,
    )
    assert status == 200, replayed
    assert headers.get("Idempotent-Replay") == "true"
    assert replayed["workout_id"] == workout_id
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 1

    status, replayed, headers = _add_set_preserved(
        ios, new_token, old_pairing, workout_id, item,
        key=set_key, set_index=1, origin_device_id=old_pairing,
    )
    assert status == 200, replayed
    assert headers.get("Idempotent-Replay") == "true"
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (workout_id,),
    )) == 1

    # A new preserved operation from the first re-paired phone is stored under both the
    # current device and the preserved pairing.
    new_set_key = uuid.uuid4().hex
    new_set_body = _set_payload(item, set_index=2, origin_device_id=old_pairing)
    status, added, _headers = _post_preserved(
        ios, f"/api/ios/v1/workouts/{workout_id}/sets",
        token=new_token, key=new_set_key, pairing=old_pairing, payload=new_set_body,
    )
    assert status == 200, added
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (workout_id,),
    )) == 2
    assert _scalar(
        ios["path"],
        "SELECT COUNT(*) FROM ios_operation_receipt WHERE operation_id = ?",
        (str(uuid.UUID(new_set_key)),),
    ) == 2

    # A second re-pairing still resolves that receipt through the preserved pairing, so the
    # work is replayed, never duplicated, and a changed payload is still a conflict.
    newer_token, _newer_device = _repaired(ios, new_device["device_id"], label="Third iPhone")
    status, replayed, headers = _post_preserved(
        ios, f"/api/ios/v1/workouts/{workout_id}/sets",
        token=newer_token, key=new_set_key, pairing=old_pairing, payload=new_set_body,
    )
    assert status == 200, replayed
    assert headers.get("Idempotent-Replay") == "true"
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (workout_id,),
    )) == 2
    status, conflict, _headers = _post_preserved(
        ios, f"/api/ios/v1/workouts/{workout_id}/sets",
        token=newer_token, key=new_set_key, pairing=old_pairing,
        payload={**new_set_body, "reps": 5},
    )
    assert status == 409, conflict
    assert conflict["code"] == "idempotency_conflict"


def test_preserved_replay_beyond_receipt_retention_does_not_duplicate(ios):
    old_token, old_device = _paired(ios)
    old_pairing = old_device["device_id"]
    status, plan = _issue(ios, old_token)
    assert status == 200, plan
    item = _first_item(plan["plan"])

    start_key = uuid.uuid4().hex
    status, started = _start(ios, old_token, plan["issued_plan_id"], key=start_key)
    assert status == 200, started
    workout_id = started["workout_id"]
    set_key = uuid.uuid4().hex
    set_body = _set_payload(item, set_index=1, origin_device_id=old_pairing)
    status, added = _add_set(
        ios, old_token, workout_id, item, set_index=1, key=set_key,
        origin_device_id=old_pairing,
    )
    assert status == 200, added
    finish_key = uuid.uuid4().hex
    finish_body = _complete_payload()
    status, completed = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/complete",
        method="POST", payload=finish_body, token=old_token, key=finish_key,
    )
    assert status == 200, completed
    assert completed["status"] == "completed"

    # Preserved work is kept indefinitely; after the finite receipt window has passed, the
    # outbox still holds these operations. Simulate expiry by deleting the receipts.
    store = db.Store(ios["path"])
    try:
        store.connection.execute("DELETE FROM ios_operation_receipt")
        store.connection.commit()
    finally:
        store.close()
    new_token, _new_device = _repaired(ios, old_pairing)

    # Start adoption covers a replayed start of the consumed plan.
    status, adopted, _headers = _start_preserved(
        ios, new_token, old_pairing, plan["issued_plan_id"], key=start_key,
        body={"issued_plan_id": plan["issued_plan_id"],
              "execution_id": plan["execution_id"]},
    )
    assert status == 200, adopted
    assert adopted["workout_id"] == workout_id
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM workout_session")) == 1

    # Set-index/content matching covers a replayed set on the now-completed session.
    status, replayed, _headers = _post_preserved(
        ios, f"/api/ios/v1/workouts/{workout_id}/sets",
        token=new_token, key=set_key, pairing=old_pairing, payload=set_body,
    )
    assert status == 200, replayed
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM workout_set WHERE workout_id = ?",
        (workout_id,),
    )) == 1

    # Finish handling covers a replayed finish without repeating materialisation or its event.
    status, replayed, _headers = _post_preserved(
        ios, f"/api/ios/v1/workouts/{workout_id}/complete",
        token=new_token, key=finish_key, pairing=old_pairing, payload=finish_body,
    )
    assert status == 200, replayed
    assert replayed["status"] == "completed"
    assert int(_scalar(
        ios["path"], "SELECT COUNT(*) FROM session WHERE session_id = ?",
        (workout_id,),
    )) == 1
    assert int(_scalar(
        ios["path"],
        "SELECT COUNT(*) FROM workout_event WHERE workout_id = ? AND event_type = 'end'",
        (workout_id,),
    )) == 1


def test_preserved_header_is_validated_on_prescription_and_illness_routes(ios, monkeypatch):
    _enabled(monkeypatch)
    token, _device = _paired(ios)
    for path, payload in (
        ("/api/ios/v1/prescriptions", {}),
        ("/api/ios/v1/illness", {"action": "start", "date": "2026-12-19"}),
        ("/api/ios/v1/healthkit/samples", {"samples": []}),
        ("/api/ios/v1/deload/postpone", {}),
        ("/api/ios/v1/devices/watch", {"label": "Watch"}),
    ):
        status, refused, _headers = _post_preserved(
            ios, path, token=token, key=uuid.uuid4().hex,
            pairing="not-a-pairing", payload=payload,
        )
        assert status == 400, (path, refused)
        assert refused["code"] == "preserved_pairing_unknown", (path, refused)


def test_preserved_prescription_replay_does_not_issue_a_second_plan(ios, monkeypatch):
    _enabled(monkeypatch)
    old_token, old_device = _paired(ios)
    key = uuid.uuid4().hex
    status, queued = _issue(ios, old_token, key=key, wait=False)
    assert status == 202, queued
    plans_before = int(_scalar(ios["path"], "SELECT COUNT(*) FROM ios_issued_plan"))

    new_token, _new_device = _repaired(ios, old_device["device_id"])
    # The held prescription request committed before the wipe; replaying it under the
    # new pairing with the preserved header must return the stored receipt, not queue
    # a second issuance that supersedes the live plan.
    status, replay, headers = _post_preserved(
        ios, "/api/ios/v1/prescriptions", token=new_token, key=key,
        pairing=old_device["device_id"], payload={},
    )
    assert status == 202, replay
    assert replay == queued
    assert headers.get("Idempotent-Replay") == "true"
    assert int(_scalar(ios["path"], "SELECT COUNT(*) FROM ios_issued_plan")) == plans_before


def test_preserved_illness_replay_returns_the_stored_receipt(ios, monkeypatch):
    _enabled(monkeypatch)
    old_token, old_device = _paired(ios)
    key = uuid.uuid4().hex
    payload = {"action": "start", "date": "2026-12-19", "note": "cold"}
    status, first = _request(
        ios["base"], "/api/ios/v1/illness", method="POST", payload=payload,
        token=old_token, key=key,
    )
    assert status == 200, first

    new_token, _new_device = _repaired(ios, old_device["device_id"])
    status, replay, headers = _post_preserved(
        ios, "/api/ios/v1/illness", token=new_token, key=key,
        pairing=old_device["device_id"], payload=payload,
    )
    assert status == 200, replay
    assert replay == first
    assert headers.get("Idempotent-Replay") == "true"

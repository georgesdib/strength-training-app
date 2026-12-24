"""Daily pre-generation, London expiry and plan-validity invalidation (strength-app#5)."""

from __future__ import annotations

import datetime as dt
import json
import shutil
import threading
import time
import urllib.error
import urllib.request
import uuid
from types import SimpleNamespace

import pytest
from conftest import make_training

from strength_coach import ios_config, plan_validity, settings_profile
from strength_coach.features import breaks
from strength_coach.features import deload as deload_feature
from strength_coach.store import db, importer, ios_devices, ios_workflow, repositories
from strength_coach.web import ios_plan_worker, plan_requests
from strength_coach.web import server as web_server
from strength_coach.web.server import create_server

TODAY = "2026-12-20"
NOW_0200 = dt.datetime(2026, 12, 20, 2, 0, tzinfo=dt.UTC)  # 02:00 London (GMT)


@pytest.fixture
def store(tmp_path):
    with db.Store(tmp_path / "coach.db") as opened:
        yield opened


def _phone(conn, device_id="phone-1", *, revoked=False):
    conn.execute(
        "INSERT INTO ios_device (device_id, label, token_hash, created_at, kind, revoked_at) "
        "VALUES (?, 'iPhone', ?, '2026-12-01T00:00:00+00:00', 'phone', ?)",
        (device_id, f"hash-{device_id}",
         "2026-12-19T00:00:00+00:00" if revoked else None),
    )
    return device_id


def _plans(conn):
    return [dict(row) for row in conn.execute(
        "SELECT * FROM ios_issued_plan ORDER BY created_at, issued_plan_id"
    )]


# --- expiry rule ------------------------------------------------------------


@pytest.mark.parametrize(
    ("ready", "for_date", "expected"),
    [
        # Pre-generated at 02:00 GMT: kept until 22:00 London the same day.
        ("2026-12-20T02:00:00+00:00", "2026-12-20", "2026-12-20T22:00:00+00:00"),
        # BST: 22:00 London is 21:00 UTC.
        ("2026-06-01T01:00:00+00:00", "2026-06-01", "2026-06-01T21:00:00+00:00"),
        # Ready at 21:30 London: the one-hour floor wins over the 22:00 floor.
        ("2026-12-20T21:30:00+00:00", "2026-12-20", "2026-12-20T22:30:00+00:00"),
        # Late evening: a full hour even past midnight.
        ("2026-12-20T23:30:00+00:00", "2026-12-20", "2026-12-21T00:30:00+00:00"),
        # BST late evening: ready 23:30 London (22:30 UTC), expires 00:30 London.
        ("2026-06-01T22:30:00+00:00", "2026-06-01", "2026-06-01T23:30:00+00:00"),
        # Spring-forward day: 22:00 BST is still 21:00 UTC.
        ("2026-03-29T01:30:00+00:00", "2026-03-29", "2026-03-29T21:00:00+00:00"),
        # Autumn-back day: 22:00 GMT is 22:00 UTC.
        ("2026-10-25T02:00:00+00:00", "2026-10-25", "2026-10-25T22:00:00+00:00"),
        # Exactly 21:00 ready: both floors agree.
        ("2026-12-20T21:00:00+00:00", "2026-12-20", "2026-12-20T22:00:00+00:00"),
    ],
)
def test_plan_expiry_is_later_of_one_hour_and_2200_london(ready, for_date, expected):
    expires = plan_validity.plan_expires_at(dt.datetime.fromisoformat(ready), for_date)
    assert expires.isoformat() == expected


def test_london_today_rolls_over_at_london_midnight():
    # 23:30 UTC in June is already tomorrow in London.
    assert plan_validity.london_today(
        dt.datetime(2026, 6, 1, 23, 30, tzinfo=dt.UTC)
    ) == dt.date(2026, 6, 2)
    assert plan_validity.london_today(NOW_0200) == dt.date(2026, 12, 20)


# --- fingerprint ------------------------------------------------------------


def test_fingerprint_changes_with_settings_but_not_cardio_or_future_save(store):
    conn = store.connection
    before = plan_validity.fingerprint(conn, TODAY)

    settings_profile.save(
        conn, set_values={"cardio.max_hr_bpm": 190}, effective_from=TODAY,
    )
    assert plan_validity.fingerprint(conn, TODAY) == before

    settings_profile.save(
        conn, set_values={"warmup.enabled": False}, effective_from="2026-12-21",
    )
    assert plan_validity.fingerprint(conn, TODAY) == before

    settings_profile.save(
        conn, set_values={"warmup.enabled": False}, effective_from=TODAY,
    )
    assert plan_validity.fingerprint(conn, TODAY) != before


def test_logging_a_workout_does_not_change_the_fingerprint(store):
    conn = store.connection
    before = plan_validity.fingerprint(conn, TODAY)
    training = make_training([
        {"Date": TODAY, "Exercise": "Competition Squat", "Weight_Used": "140",
         "RIR": "2", "Reps_Done": "3"},
    ])
    importer.import_export(
        conn, training, training_sha256=importer.sha256_frame(training),
    )
    assert plan_validity.fingerprint(conn, TODAY) == before


# --- ensure / pre-generation -------------------------------------------------


def test_ensure_creates_default_plan_once_and_keeps_it(store):
    conn = store.connection
    _phone(conn)
    _phone(conn, "phone-revoked", revoked=True)

    first = plan_requests.ensure_todays_plans(conn, now=NOW_0200)
    assert [(r["action"], r["reason"]) for r in first] == [
        ("created", "no_valid_plan")
    ]
    rows = _plans(conn)
    assert len(rows) == 1
    assert rows[0]["plan_origin"] == "pregenerated"
    assert rows[0]["for_date"] == TODAY
    assert json.loads(rows[0]["settings_json"]) == {
        "session_type": "auto", "minimum_session": False,
    }
    assert rows[0]["validity_fingerprint"] == plan_validity.fingerprint(conn, TODAY)

    second = plan_requests.ensure_todays_plans(
        conn, now=NOW_0200 + dt.timedelta(minutes=10)
    )
    assert [(r["action"], r["reason"]) for r in second] == [
        ("kept", "valid_plan_exists")
    ]
    assert len(_plans(conn)) == 1  # idempotent: no duplicate, no overwrite


def test_ensure_keeps_a_plan_requested_before_0200(store):
    conn = store.connection
    pairing = _phone(conn)
    queued = plan_requests.queue_plan_request(
        conn, device_id=pairing, pairing_device_id=pairing,
        config=ios_config.load_config(), today=TODAY,
        now=dt.datetime(2026, 12, 20, 1, 55, tzinfo=dt.UTC),
    )
    results = plan_requests.ensure_todays_plans(conn, now=NOW_0200)
    assert results[0]["action"] == "kept"
    assert results[0]["issued_plan_id"] == queued["issued_plan_id"]
    assert len(_plans(conn)) == 1


def test_ensure_skips_when_todays_plan_was_consumed(store):
    conn = store.connection
    pairing = _phone(conn)
    queued = plan_requests.queue_plan_request(
        conn, device_id=pairing, pairing_device_id=pairing,
        config=ios_config.load_config(), today=TODAY, now=NOW_0200,
    )
    conn.execute(
        "UPDATE ios_issued_plan SET status = 'ready', session_type = 'squat', "
        "plan_json = '{}', readiness_json = '{}', consumed_at = ?, "
        "plan_expires_at = '2026-12-20T22:00:00+00:00' WHERE issued_plan_id = ?",
        ("2026-12-20T07:00:00+00:00", queued["issued_plan_id"]),
    )
    results = plan_requests.ensure_todays_plans(
        conn, now=dt.datetime(2026, 12, 20, 9, 0, tzinfo=dt.UTC)
    )
    assert [(r["action"], r["reason"]) for r in results] == [
        ("skipped", "already_started")
    ]
    assert len(_plans(conn)) == 1


def test_ensure_skips_illness_without_answering_for_the_athlete(store):
    conn = store.connection
    _phone(conn)
    repositories.append_illness_event(conn, on_date="2026-12-19", kind="start")
    results = plan_requests.ensure_todays_plans(conn, now=NOW_0200)
    assert [(r["action"], r["reason"]) for r in results] == [
        ("skipped", "illness_decision_required")
    ]
    assert _plans(conn) == []


@pytest.mark.parametrize("reason", ("holiday", "deload", "test", "other"))
def test_ensure_skips_declared_break_without_generating(store, reason):
    conn = store.connection
    _phone(conn)
    breaks.record(conn, starts_on=TODAY, ends_on=TODAY, reason=reason)
    results = plan_requests.ensure_todays_plans(conn, now=NOW_0200)
    assert [(r["action"], r["reason"]) for r in results] == [
        ("skipped", "declared_break")
    ]
    assert _plans(conn) == []


def test_ensure_generates_outside_or_after_a_cancelled_break(store):
    conn = store.connection
    _phone(conn)
    breaks.record(conn, starts_on="2026-12-21", ends_on="2026-12-22", reason="holiday")
    cancelled = breaks.record(conn, starts_on=TODAY, ends_on=TODAY, reason="holiday")
    breaks.cancel(conn, cancelled)
    results = plan_requests.ensure_todays_plans(conn, now=NOW_0200)
    assert [(r["action"], r["reason"]) for r in results] == [
        ("created", "no_valid_plan")
    ]
    assert len(_plans(conn)) == 1


def test_ensure_skips_drop_confirmation(store, monkeypatch):
    conn = store.connection
    _phone(conn)
    monkeypatch.setattr(
        plan_requests, "drop_confirmation_window",
        lambda conn, day: {"applies": True, "date": day},
    )
    results = plan_requests.ensure_todays_plans(conn, now=NOW_0200)
    assert results[0]["action"] == "skipped"
    assert results[0]["reason"] == "confirmation_required"
    assert results[0]["pending"] == ["drop"]
    assert _plans(conn) == []


def test_ensure_skips_scheduled_deload_confirmation(store, monkeypatch):
    conn = store.connection
    _phone(conn)
    decision = deload_feature.DeloadDecision(
        reason="scheduled", trigger="block", block_week=4, event_id="evt-1",
        schedule_anchor="2026-11-23", window_starts_on=TODAY,
        window_ends_on="2026-12-26", owner_decision=None, owner_decision_id=None,
    )
    monkeypatch.setattr(
        deload_feature, "scheduled_decision",
        lambda conn, today, config, include_deferred=False: decision,
    )
    monkeypatch.setattr(
        deload_feature, "suggestion_copy",
        lambda scheduled, reactive, config: "deload suggested",
    )
    results = plan_requests.ensure_todays_plans(conn, now=NOW_0200)
    assert results[0]["action"] == "skipped"
    assert results[0]["reason"] == "confirmation_required"
    assert results[0]["pending"] == ["scheduled_deload"]
    assert _plans(conn) == []


def test_ensure_catch_up_window_and_mutations_switch(store):
    conn = store.connection
    _phone(conn)
    # A past date's window has closed: catch-up never creates yesterday's plan.
    past = plan_requests.ensure_todays_plans(
        conn, now=NOW_0200, for_date="2026-12-19"
    )
    assert [(r["action"], r["reason"]) for r in past] == [
        ("skipped", "window_closed")
    ]
    # Later the same London day the window is still open (missed 02:00 run).
    later = plan_requests.ensure_todays_plans(
        conn, now=dt.datetime(2026, 12, 20, 15, 0, tzinfo=dt.UTC)
    )
    assert later[0]["action"] == "created"

    config = ios_config.IOSConfig(mutations_enabled=False, receipt_retention_days=30)
    disabled = plan_requests.ensure_todays_plans(
        conn, now=NOW_0200, config=config
    )
    assert [(r["action"], r["reason"]) for r in disabled] == [
        ("skipped", "mutations_disabled")
    ]


# --- invalidation ------------------------------------------------------------


def _ready_plan(conn, pairing):
    queued = plan_requests.queue_plan_request(
        conn, device_id=pairing, pairing_device_id=pairing,
        config=ios_config.load_config(), today=TODAY, now=NOW_0200,
    )
    conn.execute(
        "UPDATE ios_issued_plan SET status = 'ready', session_type = 'squat', "
        "plan_json = '{}', readiness_json = '{}', "
        "ready_at = '2026-12-20T02:00:05+00:00', "
        "plan_expires_at = '2026-12-20T22:00:00+00:00' WHERE issued_plan_id = ?",
        (queued["issued_plan_id"],),
    )
    return queued["issued_plan_id"]


def test_settings_save_supersedes_live_plan_without_regenerating(store):
    conn = store.connection
    pairing = _phone(conn)
    issued = _ready_plan(conn, pairing)

    settings_profile.save(
        conn, set_values={"warmup.enabled": False}, effective_from=TODAY,
    )
    rows = _plans(conn)
    assert len(rows) == 1  # superseded, never deleted, never regenerated
    assert rows[0]["issued_plan_id"] == issued
    assert rows[0]["superseded_at"] is not None
    assert ios_workflow.current_plan(conn, pairing) is None


def test_future_effective_and_noop_saves_keep_the_plan(store):
    conn = store.connection
    pairing = _phone(conn)
    _ready_plan(conn, pairing)

    settings_profile.save(
        conn, set_values={"warmup.enabled": False}, effective_from="2026-12-21",
    )
    assert ios_workflow.current_plan(conn, pairing) is not None

    settings_profile.save(conn, set_values={}, effective_from=TODAY)
    assert ios_workflow.current_plan(conn, pairing) is not None


def test_legacy_plan_without_fingerprint_is_superseded_on_comparison(store):
    conn = store.connection
    pairing = _phone(conn)
    issued = _ready_plan(conn, pairing)
    conn.execute(
        "UPDATE ios_issued_plan SET validity_fingerprint = NULL "
        "WHERE issued_plan_id = ?", (issued,),
    )
    row = ios_workflow.current_plan(conn, pairing)
    assert plan_validity.supersede_if_invalid(conn, row) is True
    assert ios_workflow.current_plan(conn, pairing) is None
    assert len(_plans(conn)) == 1


# --- migration ---------------------------------------------------------------


def test_migration_0096_preserves_rows_and_defaults_origin(tmp_path):
    partial = tmp_path / "migrations-before-0096"
    partial.mkdir()
    for path in sorted(db.MIGRATIONS_DIR.glob("*.sql")):
        if path.name >= "0096":
            continue
        shutil.copy2(path, partial / path.name)
    conn = db.connect(tmp_path / "coach.db")
    try:
        db.migrate(conn, partial)
        conn.execute(
            "INSERT INTO ios_device (device_id, label, token_hash, created_at) "
            "VALUES ('device-1', 'iPhone', 'hash', '2026-12-05T10:00:00Z')"
        )
        conn.execute(
            "INSERT INTO ios_issued_plan "
            "(issued_plan_id, device_id, status, requested_session_type, settings_json, "
            " build_inputs_json, for_date, created_at, request_expires_at, "
            " pairing_device_id) "
            "VALUES ('plan-1', 'device-1', 'queued', 'auto', '{}', '{}', '2026-12-05', "
            "'2026-12-05T10:00:00Z', '2026-12-05T11:00:00Z', 'device-1')"
        )
        applied = db.migrate(conn)
        assert "0096" in applied
        row = conn.execute(
            "SELECT status, validity_fingerprint, plan_origin FROM ios_issued_plan "
            "WHERE issued_plan_id = 'plan-1'"
        ).fetchone()
        assert tuple(row) == ("queued", None, "requested")
    finally:
        conn.close()


# --- HTTP: pre-generated plan served by GET, invalidation, start refusal -----


def _request(base, path, *, method="GET", payload=None, token=None, key=None,
             timeout=15):
    headers = {}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if key:
        headers["Idempotency-Key"] = key
    request = urllib.request.Request(base + path, data=data, headers=headers,
                                       method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        finally:
            exc.close()


@pytest.fixture
def http_ios(tmp_path):
    path = tmp_path / "coach.db"
    today = plan_validity.london_today()
    rows = [
        {"Date": today.isoformat(), "Exercise": "Competition Squat",
         "Weight_Used": "140", "RIR": "2", "Reps_Done": "3"},
        {"Date": (today - dt.timedelta(days=1)).isoformat(),
         "Exercise": "Competition Deadlift", "Weight_Used": "180",
         "RIR": "2", "Reps_Done": "3"},
    ]
    training = make_training(rows)
    with db.Store(path) as opened:
        importer.import_export(
            opened.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        code = ios_devices.mint_pairing_code(opened.connection)["code"]
    httpd = create_server(path, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        status, body = _request(base, "/api/ios/v1/pair", method="POST",
                                payload={"code": code, "label": "iPhone"})
        assert status == 200, body
        yield {"base": base, "path": path, "token": body["token"],
               "device": body["device"], "today": today}
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)
        ios_plan_worker.stop_dispatcher()


def _wait_ready(http_ios, timeout=60.0):
    deadline = time.monotonic() + timeout
    while True:
        status, body = _request(http_ios["base"], "/api/ios/v1/plans/current",
                                token=http_ios["token"])
        assert status == 200, body
        if body["status"] in {"ready", "error", "none"}:
            return body
        assert time.monotonic() < deadline, body
        time.sleep(0.2)


def test_browser_phone_plans_are_read_only_and_include_plan_stats(http_ios):
    status, body = _request(http_ios["base"], "/api/ios/plans")
    assert status == 200
    assert body["plans"] == []

    with db.Store(http_ios["path"]) as opened:
        results = plan_requests.ensure_todays_plans(opened.connection)
    assert [r["action"] for r in results] == ["created"]
    ios_plan_worker.wake()
    state = _wait_ready(http_ios)

    status, body = _request(http_ios["base"], "/api/ios/plans")
    assert status == 200
    plans = body["plans"]
    assert len(plans) == 1
    plan = plans[0]
    assert plan["issued_plan_id"] == state["issued_plan_id"]
    assert plan["status"] == "ready"
    assert plan["plan_origin"] == "pregenerated"
    assert plan["for_date"] == http_ios["today"].isoformat()
    assert plan["validity"] == "current"
    assert plan["pairing_label"] == "iPhone"
    assert "last_seen_at" in plan
    assert "pairing_created_at" in plan
    assert plan["items"]
    assert "set_groups" in plan["items"][0]
    assert plan["stats"]["item_count"] == len(plan["items"])
    assert plan["stats"]["planned_sets"] >= 1

    # Reading the browser view must not consume or supersede the phone's plan.
    with db.Store(http_ios["path"]) as opened:
        pairing = ios_workflow.active_phone_pairings(opened.connection)[0]
        current = ios_workflow.current_plan(opened.connection, pairing)
    assert current["issued_plan_id"] == state["issued_plan_id"]
    assert current["consumed_at"] is None
    assert current["superseded_at"] is None


def test_web_prescription_publishes_and_web_claims_shared_plan(http_ios):
    today = http_ios["today"].isoformat()
    status, built = _request(
        http_ios["base"], "/api/prescribe", method="POST",
        payload={"date": today, "session_type": "squat"},
        timeout=60,
    )
    assert status == 200, built
    assert built["issued_plan_id"]
    assert built["execution_id"]

    status, shared = _request(http_ios["base"], "/api/plan/current")
    assert status == 200
    assert shared["shared"] is True
    assert shared["issued_plan_id"] == built["issued_plan_id"]
    assert shared["plan"]["for_date"] == today
    status, listing = _request(http_ios["base"], "/api/ios/plans")
    assert status == 200
    assert listing["plans"][0]["issued_plan_id"] == built["issued_plan_id"]

    status, phone = _request(
        http_ios["base"], "/api/ios/v1/plans/current",
        token=http_ios["token"],
    )
    assert status == 200
    assert phone["issued_plan_id"] == built["issued_plan_id"]
    assert phone["status"] == "ready"

    status, started = _request(
        http_ios["base"], "/api/workout/start", method="POST",
        payload={"issued_plan_id": built["issued_plan_id"], "note": "web claim"},
    )
    assert status == 200, started
    assert started["workout"]["workout_id"]
    status, shared = _request(http_ios["base"], "/api/plan/current")
    assert status == 200
    assert shared["plan"] is None
    status, phone = _request(
        http_ios["base"], "/api/ios/v1/plans/current",
        token=http_ios["token"],
    )
    assert status == 200
    assert phone["status"] == "none"


def test_phone_claims_web_generated_plan_and_web_loses_it(http_ios):
    today = http_ios["today"].isoformat()
    status, built = _request(
        http_ios["base"], "/api/prescribe", method="POST",
        payload={"date": today, "session_type": "squat"},
        timeout=60,
    )
    assert status == 200, built
    status, phone = _request(
        http_ios["base"], "/api/ios/v1/plans/current",
        token=http_ios["token"],
    )
    assert status == 200
    assert phone["issued_plan_id"] == built["issued_plan_id"]

    status, started = _request(
        http_ios["base"], "/api/ios/v1/workouts", method="POST",
        payload={
            "issued_plan_id": built["issued_plan_id"],
            "execution_id": built["execution_id"],
        },
        token=http_ios["token"], key=str(uuid.uuid4()),
    )
    assert status == 200, started
    workout_id = started["workout_id"]
    status, shared = _request(http_ios["base"], "/api/plan/current")
    assert status == 200
    assert shared["plan"] is None
    status, active = _request(http_ios["base"], "/api/workout/active")
    assert status == 200
    assert active["workout"]["workout_id"] == workout_id

    # A stale browser still holding the plan id reconciles to the phone's in-progress
    # execution instead of duplicating it or refusing a plan the phone already owns.
    status, body = _request(
        http_ios["base"], "/api/workout/start", method="POST",
        payload={"issued_plan_id": built["issued_plan_id"]},
    )
    assert status == 200, body
    assert body["workout"]["workout_id"] == workout_id
    status, active = _request(http_ios["base"], "/api/workout/active")
    assert status == 200
    assert active["workout"]["workout_id"] == workout_id


def test_web_can_claim_pregenerated_phone_plan(http_ios):
    with db.Store(http_ios["path"]) as opened:
        results = plan_requests.ensure_todays_plans(opened.connection)
    assert [r["action"] for r in results] == ["created"]
    ios_plan_worker.wake()
    state = _wait_ready(http_ios)
    status, shared = _request(http_ios["base"], "/api/plan/current")
    assert status == 200
    assert shared["issued_plan_id"] == state["issued_plan_id"]
    status, started = _request(
        http_ios["base"], "/api/workout/start", method="POST",
        payload={"issued_plan_id": state["issued_plan_id"]},
    )
    assert status == 200, started
    status, phone = _request(
        http_ios["base"], "/api/ios/v1/plans/current",
        token=http_ios["token"],
    )
    assert status == 200
    assert phone["status"] == "none"


def test_web_amendment_reissues_plan_and_supersedes_old(http_ios):
    with db.Store(http_ios["path"]) as opened:
        results = plan_requests.ensure_todays_plans(opened.connection)
    assert [r["action"] for r in results] == ["created"]
    ios_plan_worker.wake()
    state = _wait_ready(http_ios)
    old_id = state["issued_plan_id"]
    old_execution = state["execution_id"]

    status, body = _request(http_ios["base"], "/api/ios/plans")
    assert status == 200
    plan = body["plans"][0]
    edits = []
    structured_edit = None
    straight_edit = None
    for index, item in enumerate(plan["items"]):
        if item.get("set_groups"):
            if structured_edit is None:
                groups = [
                    {
                        "group_index": group_index,
                        "sets": group["sets"],
                        "reps_low": group["reps_low"],
                        "reps_high": group["reps_high"],
                        "load_kg": group["load_kg"],
                        "rir_target": group.get("rir_target"),
                    }
                    for group_index, group in enumerate(item["set_groups"])
                ]
                groups[0]["load_kg"] = float(groups[0]["load_kg"] or 0) + 2.5
                structured_edit = {
                    "item_index": index,
                    "exercise_id": item["exercise_id"],
                    "set_groups": groups,
                }
                edits.append(structured_edit)
        elif straight_edit is None:
            straight_edit = {
                "item_index": index,
                "exercise_id": item["exercise_id"],
                "sets": int(item["sets"]) + 1,
                "reps_low": item.get("reps_low"),
                "reps_high": item.get("reps_high"),
                "load_kg": item.get("load_kg"),
                "rir_target": item.get("rir_target"),
            }
            edits.append(straight_edit)
    assert edits

    status, amended = _request(
        http_ios["base"], "/api/ios/plans/amend", method="POST",
        payload={"issued_plan_id": old_id, "items": edits},
    )
    assert status == 200, amended
    assert amended["issued_plan_id"] != old_id
    assert amended["amended_from_issued_plan_id"] == old_id

    updated = _wait_ready(http_ios)
    assert updated["issued_plan_id"] == amended["issued_plan_id"]
    assert updated["status"] == "ready"
    assert updated["plan"]["notes"]["amendment"]["amended_from_issued_plan_id"] == old_id
    if structured_edit is not None:
        edited = updated["plan"]["items"][structured_edit["item_index"]]
        assert edited["set_groups"][0]["load_kg"] == pytest.approx(
            structured_edit["set_groups"][0]["load_kg"]
        )
    if straight_edit is not None:
        edited = updated["plan"]["items"][straight_edit["item_index"]]
        assert edited["sets"] == straight_edit["sets"]

    status, body = _request(http_ios["base"], "/api/ios/plans")
    assert status == 200
    assert body["plans"][0]["amendment"]["amended_from_issued_plan_id"] == old_id

    # A phone starting the stale old plan is refused as superseded; its existing recovery
    # flow (manual-workout recovery) preserves the captured work.
    status, body = _request(
        http_ios["base"], "/api/ios/v1/workouts", method="POST",
        payload={"issued_plan_id": old_id, "execution_id": old_execution},
        token=http_ios["token"], key=str(uuid.uuid4()),
    )
    assert status == 410, body
    assert body["code"] == "plan_superseded"


def test_web_amendment_substitutes_and_adds_exercises(http_ios):
    with db.Store(http_ios["path"]) as opened:
        results = plan_requests.ensure_todays_plans(opened.connection)
    assert [r["action"] for r in results] == ["created"]
    ios_plan_worker.wake()
    state = _wait_ready(http_ios)
    status, body = _request(http_ios["base"], "/api/ios/plans")
    assert status == 200
    plan = body["plans"][0]
    items = plan["items"]
    existing = {str(item["exercise_id"]) for item in items}
    candidates = [
        exercise_id for exercise_id in (
            "competition_squat", "conventional_deadlift", "back_extension",
        )
        if exercise_id not in existing
    ]
    assert len(candidates) >= 2
    target = next(item for item in items if not item.get("set_groups"))
    target_index = int(target["order_index"])
    anchor = items[-1]
    anchor_index = int(anchor["order_index"])
    new_max = max(int(item["order_index"]) for item in items) + 1

    status, amended = _request(
        http_ios["base"], "/api/ios/plans/amend", method="POST",
        payload={
            "issued_plan_id": state["issued_plan_id"],
            "items": [
                {
                    "op": "substitute",
                    "plan_item_index": target_index,
                    "exercise_id": candidates[0],
                },
                {
                    "op": "add",
                    "after_plan_item_index": anchor_index,
                    "exercise_id": candidates[1],
                    "sets": 2,
                    "reps_low": 5,
                    "reps_high": 8,
                    "rir_target": 2,
                },
            ],
        },
    )
    assert status == 200, amended
    updated = _wait_ready(http_ios)
    updated_items = updated["plan"]["items"]
    substituted = next(
        item for item in updated_items
        if int(item.get("order_index", -1)) == target_index
    )
    assert substituted["exercise_id"] == candidates[0]
    assert substituted["substitution_for"] == target["exercise_id"]
    added = next(
        item for item in updated_items
        if int(item.get("order_index", -1)) == new_max
    )
    assert added["exercise_id"] == candidates[1]
    assert added["sets"] == 2
    assert added["reps_low"] == 5
    assert added["reps_high"] == 8
    assert added["essential"] is False
    anchor_after = next(
        position for position, item in enumerate(updated_items)
        if int(item.get("order_index", -1)) == anchor_index
    )
    assert updated_items.index(added) == anchor_after + 1
    amendment = updated["plan"]["notes"]["amendment"]
    assert {change["kind"] for change in amendment["changes"]} == {
        "substitution", "addition"
    }


def test_web_amendment_rejects_constraint_veto_without_issuing(http_ios):
    with db.Store(http_ios["path"]) as opened:
        results = plan_requests.ensure_todays_plans(opened.connection)
    assert [r["action"] for r in results] == ["created"]
    ios_plan_worker.wake()
    state = _wait_ready(http_ios)
    status, body = _request(http_ios["base"], "/api/ios/plans")
    assert status == 200
    plan = body["plans"][0]
    anchor_index = int(plan["items"][-1]["order_index"])
    with db.Store(http_ios["path"]) as opened:
        repositories.append_athlete_constraint(
            opened.connection, kind="injury", region="low_back",
            severity="hard_exclude",
            forbidden_exercises=["back_extension"],
        )
    status, body = _request(
        http_ios["base"], "/api/ios/plans/amend", method="POST",
        payload={
            "issued_plan_id": state["issued_plan_id"],
            "items": [{
                "op": "add",
                "after_plan_item_index": anchor_index,
                "exercise_id": "back_extension",
                "sets": 2,
                "reps_low": 8,
                "reps_high": 12,
                "rir_target": 2,
            }],
        },
    )
    assert status == 400, body
    assert body["code"] == "constraint_veto"
    status, current = _request(
        http_ios["base"], "/api/ios/v1/plans/current",
        token=http_ios["token"],
    )
    assert status == 200
    assert current["issued_plan_id"] == state["issued_plan_id"]


def test_web_discard_drops_plan_from_phone_view(http_ios):
    with db.Store(http_ios["path"]) as opened:
        results = plan_requests.ensure_todays_plans(opened.connection)
    assert [r["action"] for r in results] == ["created"]
    ios_plan_worker.wake()
    state = _wait_ready(http_ios)

    status, body = _request(
        http_ios["base"], "/api/ios/plans/discard", method="POST",
        payload={"issued_plan_id": state["issued_plan_id"]},
    )
    assert status == 200, body
    assert body["outcome"] == "discarded"

    status, body = _request(http_ios["base"], "/api/ios/plans")
    assert status == 200
    assert body["plans"] == []
    status, current = _request(
        http_ios["base"], "/api/ios/v1/plans/current",
        token=http_ios["token"],
    )
    assert status == 200
    assert current["status"] == "none"

    status, body = _request(
        http_ios["base"], "/api/ios/v1/workouts", method="POST",
        payload={
            "issued_plan_id": state["issued_plan_id"],
            "execution_id": state["execution_id"],
        },
        token=http_ios["token"], key=str(uuid.uuid4()),
    )
    assert status == 410, body
    assert body["code"] == "plan_superseded"


def test_plan_suggestion_returns_proposal_without_writing(http_ios, monkeypatch):
    with db.Store(http_ios["path"]) as opened:
        results = plan_requests.ensure_todays_plans(opened.connection)
    assert [r["action"] for r in results] == ["created"]
    ios_plan_worker.wake()
    state = _wait_ready(http_ios)
    status, body = _request(http_ios["base"], "/api/ios/plans")
    assert status == 200
    plan = body["plans"][0]
    target = next(item for item in plan["items"] if not item.get("set_groups"))
    target_index = int(target["order_index"])
    new_sets = int(target["sets"]) + 1
    reply_payload = {
        "reply": "Increase the accessory sets by one.",
        "operations": [{
            "op": "edit",
            "plan_item_index": target_index,
            "sets": new_sets,
        }],
    }

    class FakeClient:
        available = True
        model = "fake-model"

        def __init__(self):
            self.prompts: list[str] = []

        def complete(self, prompt, *, system=None, max_tokens=None):
            self.prompts.append(prompt)
            return SimpleNamespace(
                text=json.dumps(reply_payload), model="fake-model", tokens=42,
            )

    fake = FakeClient()
    monkeypatch.setattr(
        web_server, "load_settings",
        lambda: SimpleNamespace(enabled=True, daily_tokens=150_000),
    )
    monkeypatch.setattr(web_server, "build_client", lambda settings=None: fake)

    status, body = _request(
        http_ios["base"], "/api/ios/plans/suggest", method="POST",
        payload={
            "issued_plan_id": state["issued_plan_id"],
            "messages": [{"role": "user", "content": "make it a bit harder"}],
            "health_consent": True,
        },
    )
    assert status == 200, body
    assert body["reply"] == reply_payload["reply"]
    assert body["proposal"] is not None
    assert body["proposal"]["changes"][0]["kind"] == "edit"
    proposed = next(
        item for item in body["proposal"]["plan"]["items"]
        if int(item.get("order_index", -1)) == target_index
    )
    assert proposed["sets"] == new_sets
    assert fake.prompts
    assert "Current plan facts" in fake.prompts[0]
    assert http_ios["device"]["device_id"] not in fake.prompts[0]

    # Nothing was written yet; the phone's current plan is unchanged.
    status, current = _request(
        http_ios["base"], "/api/ios/v1/plans/current",
        token=http_ios["token"],
    )
    assert status == 200
    assert current["issued_plan_id"] == state["issued_plan_id"]
    current_target = next(
        item for item in current["plan"]["items"]
        if int(item.get("order_index", -1)) == target_index
    )
    assert current_target["sets"] == int(target["sets"])

    # Accept follows the same amendment path and issues a replacement plan.
    status, amended = _request(
        http_ios["base"], "/api/ios/plans/amend", method="POST",
        payload={
            "issued_plan_id": state["issued_plan_id"],
            "items": body["operations"],
        },
    )
    assert status == 200, amended
    accepted = _wait_ready(http_ios)
    assert accepted["issued_plan_id"] == amended["issued_plan_id"]
    accepted_target = next(
        item for item in accepted["plan"]["items"]
        if int(item.get("order_index", -1)) == target_index
    )
    assert accepted_target["sets"] == new_sets

    # Consent is required before any facts leave the server.
    calls_before = len(fake.prompts)
    status, body = _request(
        http_ios["base"], "/api/ios/plans/suggest", method="POST",
        payload={
            "issued_plan_id": state["issued_plan_id"],
            "messages": [{"role": "user", "content": "change it"}],
        },
    )
    assert status == 400, body
    assert len(fake.prompts) == calls_before


def test_browser_paired_devices_lists_and_clears(http_ios):
    phone_id = http_ios["device"]["device_id"]
    with db.Store(http_ios["path"]) as opened:
        watch = ios_devices.mint_watch(
            opened.connection, parent_device_id=phone_id,
        )
    watch_id = watch["device"]["device_id"]

    status, body = _request(http_ios["base"], "/api/ios/devices")
    assert status == 200
    devices = {row["device_id"]: row for row in body["devices"]}
    assert devices[phone_id]["revoked_at"] is None
    assert devices[watch_id]["revoked_at"] is None

    status, body = _request(
        http_ios["base"], "/api/ios/devices/revoke", method="POST",
        payload={"device_id": phone_id},
    )
    assert status == 200
    assert body["result"]["device_id"] == phone_id
    assert body["result"]["already_revoked"] is False
    assert watch_id in body["result"]["revoked_watch_ids"]
    devices = {row["device_id"]: row for row in body["devices"]}
    assert devices[phone_id]["revoked_at"] is not None
    assert devices[watch_id]["revoked_at"] is not None


def test_pregenerated_plan_is_served_by_get_and_invalidated_by_settings(http_ios):
    # The 02:00 job: ensure + build, no phone request involved.
    with db.Store(http_ios["path"]) as opened:
        results = plan_requests.ensure_todays_plans(opened.connection)
    assert [r["action"] for r in results] == ["created"]
    ios_plan_worker.wake()

    state = _wait_ready(http_ios)
    assert state["status"] == "ready", state
    assert state["for_date"] == http_ios["today"].isoformat()
    # Expiry is the London rule, not a fixed TTL from ready time.
    with db.Store(http_ios["path"]) as opened:
        row = opened.connection.execute(
            "SELECT ready_at FROM ios_issued_plan WHERE issued_plan_id = ?",
            (state["issued_plan_id"],),
        ).fetchone()
    expected = plan_validity.plan_expires_at(
        dt.datetime.fromisoformat(str(row["ready_at"])), http_ios["today"]
    )
    assert state["plan_expires_at"] == ios_workflow.iso(expected)

    # A plan-affecting settings change effective today invalidates without
    # regenerating: GET returns none until the athlete requests a new plan.
    with db.Store(http_ios["path"]) as opened:
        settings_profile.save(
            opened.connection, set_values={"warmup.enabled": False},
            effective_from=http_ios["today"].isoformat(),
        )
        rows = _plans(opened.connection)
    assert len(rows) == 1
    assert rows[0]["superseded_at"] is not None

    status, body = _request(http_ios["base"], "/api/ios/v1/plans/current",
                            token=http_ios["token"])
    assert (status, body) == (200, {"status": "none"})

    # Starting the invalidated cached plan is refused as superseded.
    status, body = _request(
        http_ios["base"], "/api/ios/v1/workouts", method="POST",
        payload={"issued_plan_id": state["issued_plan_id"],
                 "execution_id": state["execution_id"]},
        token=http_ios["token"], key=str(uuid.uuid4()),
    )
    assert status == 410, body
    assert body["code"] == "plan_superseded"

    # POST remains a request for a new plan (no cache-hit semantics).
    status, body = _request(
        http_ios["base"], "/api/ios/v1/prescriptions", method="POST",
        payload={}, token=http_ios["token"], key=str(uuid.uuid4()),
    )
    assert status == 202, body
    assert body["issued_plan_id"] != state["issued_plan_id"]
    assert _wait_ready(http_ios)["status"] == "ready"


def test_ios_plan_amend_route_is_authenticated_owned_and_idempotent(http_ios):
    with db.Store(http_ios["path"]) as opened:
        results = plan_requests.ensure_todays_plans(opened.connection)
    assert [r["action"] for r in results] == ["created"]
    ios_plan_worker.wake()
    state = _wait_ready(http_ios)
    assert state["status"] == "ready"
    items = state["plan"]["items"]
    target = next(item for item in items if not item.get("set_groups"))
    operation = {
        "op": "edit",
        "plan_item_index": int(target["order_index"]),
        "sets": int(target["sets"]) + 1,
    }
    payload = {"issued_plan_id": state["issued_plan_id"], "items": [operation]}

    status, body = _request(
        http_ios["base"], "/api/ios/v1/plans/amend", method="POST", payload=payload,
    )
    assert status == 401, body

    with db.Store(http_ios["path"]) as opened:
        code = ios_devices.mint_pairing_code(opened.connection)["code"]
    status, paired = _request(
        http_ios["base"], "/api/ios/v1/pair", method="POST",
        payload={"code": code, "label": "Second iPhone"},
    )
    assert status == 200, paired
    status, body = _request(
        http_ios["base"], "/api/ios/v1/plans/amend", method="POST",
        payload=payload, token=paired["token"], key=str(uuid.uuid4()),
    )
    assert status == 404, body
    assert body["code"] == "plan_not_found"

    status, body = _request(
        http_ios["base"], "/api/ios/v1/plans/amend", method="POST",
        payload=payload, token=http_ios["token"],
    )
    assert status == 400, body
    assert body["code"] == "idempotency_key_required"

    key = str(uuid.uuid4())
    status, amended = _request(
        http_ios["base"], "/api/ios/v1/plans/amend", method="POST",
        payload=payload, token=http_ios["token"], key=key,
    )
    assert status == 200, amended
    assert amended["issued_plan_id"] != state["issued_plan_id"]
    status, replay = _request(
        http_ios["base"], "/api/ios/v1/plans/amend", method="POST",
        payload=payload, token=http_ios["token"], key=key,
    )
    assert status == 200, replay
    assert replay == amended
    assert _wait_ready(http_ios)["issued_plan_id"] == amended["issued_plan_id"]


def test_ios_plan_suggest_route_is_owned_and_forwards_conversation(
    http_ios, monkeypatch,
):
    with db.Store(http_ios["path"]) as opened:
        results = plan_requests.ensure_todays_plans(opened.connection)
    assert [r["action"] for r in results] == ["created"]
    ios_plan_worker.wake()
    state = _wait_ready(http_ios)
    assert state["status"] == "ready"
    messages = [{"role": "user", "content": "Use fewer sets this week."}]
    payload = {
        "issued_plan_id": state["issued_plan_id"],
        "messages": messages,
        "health_consent": True,
    }

    status, body = _request(
        http_ios["base"], "/api/ios/v1/plans/suggest", method="POST", payload=payload,
    )
    assert status == 401, body

    status, body = _request(
        http_ios["base"], "/api/ios/v1/plans/suggest", method="POST",
        payload={**payload, "health_consent": False}, token=http_ios["token"],
    )
    assert status == 400, body
    assert "consent" in str(body)

    with db.Store(http_ios["path"]) as opened:
        code = ios_devices.mint_pairing_code(opened.connection)["code"]
    status, paired = _request(
        http_ios["base"], "/api/ios/v1/pair", method="POST",
        payload={"code": code, "label": "Second iPhone"},
    )
    assert status == 200, paired
    status, body = _request(
        http_ios["base"], "/api/ios/v1/plans/suggest", method="POST",
        payload=payload, token=paired["token"],
    )
    assert status == 404, body
    assert body["code"] == "plan_not_found"

    seen = {}

    def fake_suggest(self, conn, body):
        seen["body"] = body
        return {
            "reply": "Fewer sets it is.",
            "operations": [],
            "proposal": None,
            "warnings": [],
            "model": "test-model",
            "tokens": 7,
        }

    monkeypatch.setattr(web_server.Handler, "_suggest_plan", fake_suggest)
    status, body = _request(
        http_ios["base"], "/api/ios/v1/plans/suggest", method="POST",
        payload=payload, token=http_ios["token"],
    )
    assert status == 200, body
    assert body["reply"] == "Fewer sets it is."
    assert seen["body"]["issued_plan_id"] == state["issued_plan_id"]
    assert seen["body"]["messages"] == messages

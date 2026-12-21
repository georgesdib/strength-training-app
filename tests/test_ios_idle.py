"""Phase 6.1: idle warning and lazy abandonment."""

# The shared HTTP fixture and helpers are intentionally imported from test_ios_workflow.
# ruff: noqa: F401, F811

from __future__ import annotations

import datetime
import uuid

from test_ios_workflow import _issue, _paired, _request, _start, ios

from strength_coach.store import db


def _set_activity(path, workout_id, when):
    store = db.Store(path)
    try:
        store.connection.execute(
            "UPDATE workout_session SET last_activity_at = ? WHERE workout_id = ?",
            (when.isoformat(), workout_id),
        )
        store.connection.commit()
    finally:
        store.close()


def _activity(path, workout_id):
    store = db.Store(path)
    try:
        return store.connection.execute(
            "SELECT status, last_activity_at FROM workout_session WHERE workout_id = ?",
            (workout_id,),
        ).fetchone()
    finally:
        store.close()


def test_today_and_execution_gets_never_abandon_stale_workouts(ios):
    token, _ = _paired(ios)
    status, issue = _issue(ios, token)
    assert status == 200, issue
    status, started = _start(ios, token, issue["issued_plan_id"])
    assert status == 200, started
    workout_id = started["workout_id"]
    now = datetime.datetime.now(datetime.UTC)

    _set_activity(ios["path"], workout_id, now - datetime.timedelta(hours=4))
    status, execution = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/execution", token=token,
    )
    assert status == 200
    assert execution["stale"] is True
    assert execution["status"] == "in_progress"

    _set_activity(ios["path"], workout_id, now - datetime.timedelta(days=2))
    status, today = _request(ios["base"], "/api/ios/v1/today", token=token)
    assert status == 200
    assert today["active_workout"]["workout_id"] == workout_id
    assert _activity(ios["path"], workout_id)["status"] == "in_progress"

    # The explicit abandon mutation remains available as the safety valve.
    status, abandoned = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/abandon",
        method="POST", payload={}, token=token, key=uuid.uuid4().hex,
    )
    assert status == 200, abandoned
    assert _activity(ios["path"], workout_id)["status"] == "abandoned"

def test_a_correction_counts_as_activity(ios):
    """A fix is a sign of life: it must move last_activity_at like a new set does."""
    token, _ = _paired(ios)
    status, issue = _issue(ios, token)
    assert status == 200, issue
    status, started = _start(ios, token, issue["issued_plan_id"])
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
    set_id = logged["sets"][-1]["set_id"]
    stale = datetime.datetime.now(datetime.UTC) - datetime.timedelta(hours=2)
    _set_activity(ios["path"], workout_id, stale)

    status, corrected = _request(
        ios["base"], f"/api/ios/v1/workouts/{workout_id}/update-set", method="POST",
        payload={"set_id": set_id, "load_kg": 145.0, "reps": 3, "rir": 1},
        token=token, key=uuid.uuid4().hex,
    )

    assert status == 200, corrected
    row = _activity(ios["path"], workout_id)
    assert row["last_activity_at"] != stale.isoformat()

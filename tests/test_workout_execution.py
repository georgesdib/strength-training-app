"""Pause/resume execution analytics: paused time is excluded, legacy output is unchanged.

These exercise `workout_execution.analytics` directly against a synthetic in-memory store
(the HTTP ingestion path is covered in tests/test_ios_workflow.py), so they run in the
blocking lane that excludes the live-server workflow file.
"""

from __future__ import annotations

import datetime
import json
import uuid

from strength_coach import workout_execution
from strength_coach.store import db

BASE = datetime.datetime(2024, 1, 1, 18, 0, tzinfo=datetime.UTC)
# Every synthetic workout spans 600 wall-clock seconds unless a test says otherwise.
ENDED_OFFSET = 600


def _stamp(offset: int) -> str:
    return (BASE + datetime.timedelta(seconds=offset)).isoformat()


def _event_id(index: int) -> str:
    return f"00000000-0000-4000-8000-{index:012d}"


def _store(events=(), *, ended_offset: int | None = ENDED_OFFSET) -> db.Store:
    """A completed workout `w` with `events` as (event_type, offset[, fields]) tuples."""
    store = db.Store(":memory:")
    conn = store.connection
    conn.execute(
        "INSERT INTO workout_session (workout_id, for_date, session_type, status, plan_json,"
        " readiness_json, started_at, ended_at) VALUES ('w', '2024-01-01', 'squat',"
        " 'completed', '[]', '{}', ?, ?)",
        (_stamp(0), _stamp(ended_offset) if ended_offset is not None else None),
    )
    for index, event in enumerate(events):
        event_type, offset = event[0], event[1]
        fields = event[2] if len(event) > 2 else {}
        conn.execute(
            "INSERT INTO workout_execution_event (event_id, workout_id, event_type,"
            " plan_item_index, local_set_id, occurred_at, received_at, device_id, payload_json)"
            " VALUES (?, 'w', ?, ?, ?, ?, ?, 'phone', ?)",
            (
                _event_id(index), event_type, fields.get("plan_item_index"),
                fields.get("local_set_id"), _stamp(offset), _stamp(offset),
                json.dumps(fields.get("payload") or {}, sort_keys=True),
            ),
        )
    conn.commit()
    return store


def _analytics(events=(), **kwargs) -> dict:
    store = _store(events, **kwargs)
    try:
        result = workout_execution.analytics(store.connection, "w", require_owner=False)
    finally:
        store.close()
    assert result is not None
    return result


def _assert_categories_sum_to_active(result: dict) -> None:
    summary = result["summary"]
    categories = (
        summary["active_lifting_s"] + summary["recorded_recovery_s"]
        + summary["exercise_transition_s"] + summary["unclassified_s"]
    )
    assert categories == result["active_elapsed_s"] == summary["active_elapsed_s"]
    assert result["total_elapsed_s"] - result["paused_s"] == result["active_elapsed_s"]
    assert summary["paused_s"] == result["paused_s"]
    assert summary["total_elapsed_s"] == result["total_elapsed_s"]


def test_pause_between_sets_is_excluded_from_active_elapsed():
    result = _analytics([
        ("set_started", 10, {"local_set_id": "s1"}),
        ("set_completed", 40, {"local_set_id": "s1"}),
        ("workout_paused", 50),
        ("workout_resumed", 110),
        ("set_started", 120, {"local_set_id": "s2"}),
        ("set_completed", 150, {"local_set_id": "s2"}),
    ])
    assert result["total_elapsed_s"] == 600
    assert result["paused_s"] == 60
    assert result["active_elapsed_s"] == 540
    # The pause sits between the sets, so neither set duration changes; it comes out of
    # the unclassified remainder instead of being counted as active time.
    assert [item["duration_s"] for item in result["sets"]] == [30, 30]
    assert result["summary"]["active_lifting_s"] == 60
    assert result["summary"]["unclassified_s"] == 480
    quality = result["data_quality"]
    assert quality["workout_paused_events"] == 1
    assert quality["workout_resumed_events"] == 1
    assert quality["unclosed_pause"] is False
    assert quality["malformed_pause_resume_events"] == 0
    _assert_categories_sum_to_active(result)


def test_pause_during_a_set_subtracts_from_that_set():
    result = _analytics([
        ("set_started", 10, {"local_set_id": "s1"}),
        ("workout_paused", 40),
        ("workout_resumed", 100),
        ("set_completed", 130, {"local_set_id": "s1"}),
    ])
    assert result["paused_s"] == 60
    assert result["sets"][0]["duration_s"] == 60
    assert result["summary"]["active_lifting_s"] == 60
    _assert_categories_sum_to_active(result)


def test_pause_across_a_rest_subtracts_from_actual_rest_and_deviation():
    result = _analytics([
        ("rest_started", 100, {"payload": {"prescribed_rest_s": 60}}),
        ("workout_paused", 130),
        ("workout_resumed", 190),
        ("rest_completed", 220),
    ])
    assert result["paused_s"] == 60
    rest = result["rests"][0]
    assert rest["actual_rest_s"] == 60
    assert rest["deviation_s"] == 0
    assert rest["deviation_pct"] == 0
    assert result["summary"]["recorded_recovery_s"] == 60
    _assert_categories_sum_to_active(result)


def test_pause_across_an_exercise_and_a_transition_subtracts_from_both():
    result = _analytics([
        ("exercise_started", 10, {"plan_item_index": 0}),
        ("workout_paused", 100),
        ("workout_resumed", 160),
        ("exercise_completed", 310, {"plan_item_index": 0}),
        ("workout_paused", 340),
        ("workout_resumed", 370),
        ("exercise_started", 400, {"plan_item_index": 1}),
        ("exercise_completed", 460, {"plan_item_index": 1}),
    ])
    assert result["paused_s"] == 90
    assert result["active_elapsed_s"] == 510
    assert [item["duration_s"] for item in result["exercises"]] == [240, 60]
    # The 310-400 transition gap loses the 30 paused seconds inside it.
    assert result["summary"]["exercise_transition_s"] == 60
    _assert_categories_sum_to_active(result)


def test_repeated_pause_counts_once_and_is_malformed():
    # Pause is a state, not a counter: the second pause while already paused neither
    # extends the interval nor needs a second resume, and overlapping paused time is
    # unioned rather than double-counted.
    result = _analytics([
        ("workout_paused", 50),
        ("workout_paused", 70),
        ("workout_resumed", 110),
        ("workout_paused", 200),
        ("workout_resumed", 230),
    ])
    assert result["paused_s"] == 90
    assert result["active_elapsed_s"] == 510
    quality = result["data_quality"]
    assert quality["workout_paused_events"] == 3
    assert quality["workout_resumed_events"] == 2
    assert quality["unclosed_pause"] is False
    assert quality["malformed_pause_resume_events"] == 1
    _assert_categories_sum_to_active(result)


def test_trailing_pause_extends_to_workout_end_and_is_flagged():
    result = _analytics([
        ("set_started", 10, {"local_set_id": "s1"}),
        ("set_completed", 40, {"local_set_id": "s1"}),
        ("workout_paused", 500),
    ])
    assert result["paused_s"] == 100
    assert result["active_elapsed_s"] == 500
    quality = result["data_quality"]
    assert quality["workout_paused_events"] == 1
    assert quality["workout_resumed_events"] == 0
    assert quality["unclosed_pause"] is True
    # Unclosed is reported by its own flag, not folded into the malformed count.
    assert quality["malformed_pause_resume_events"] == 0
    _assert_categories_sum_to_active(result)


def test_unmatched_resume_is_ignored_for_arithmetic_and_reported():
    result = _analytics([
        ("workout_resumed", 100),
        ("set_started", 120, {"local_set_id": "s1"}),
        ("set_completed", 150, {"local_set_id": "s1"}),
    ])
    assert result["paused_s"] == 0
    assert result["active_elapsed_s"] == result["total_elapsed_s"] == 600
    quality = result["data_quality"]
    assert quality["workout_paused_events"] == 0
    assert quality["workout_resumed_events"] == 1
    assert quality["unclosed_pause"] is False
    assert quality["malformed_pause_resume_events"] == 1
    _assert_categories_sum_to_active(result)


def test_duplicate_pause_event_ids_remain_idempotent():
    store = _store()
    try:
        events = [
            {"event_id": str(uuid.uuid4()), "event_type": "workout_paused",
             "occurred_at": _stamp(50), "payload": {"reason": "doorbell"}},
            {"event_id": str(uuid.uuid4()), "event_type": "workout_resumed",
             "occurred_at": _stamp(110)},
        ]
        first = workout_execution.record_events(
            store.connection, workout_id="w", device_id="phone", events=events,
        )
        assert first["accepted"] == [item["event_id"] for item in events]
        assert first["duplicates"] == []
        replay = workout_execution.record_events(
            store.connection, workout_id="w", device_id="phone", events=events,
        )
        assert replay["accepted"] == []
        assert replay["duplicates"] == [item["event_id"] for item in events]
        result = workout_execution.analytics(store.connection, "w", require_owner=False)
    finally:
        store.close()
    assert result is not None
    assert result["data_quality"]["event_count"] == 2
    assert result["paused_s"] == 60
    assert result["active_elapsed_s"] == 540
    _assert_categories_sum_to_active(result)


def test_legacy_workout_without_pause_events_is_byte_identical():
    # No pause/resume events: the whole payload, serialised, is exactly what analytics
    # produced before pause semantics existed — no paused_s/active_elapsed_s fields and
    # no pause data-quality fields are added.
    result = _analytics([
        ("exercise_started", 5, {"plan_item_index": 0}),
        ("set_started", 10, {"local_set_id": "s1"}),
        ("set_completed", 40, {"local_set_id": "s1"}),
        ("rest_started", 45, {"payload": {"prescribed_rest_s": 60}}),
        ("rest_completed", 105),
        ("exercise_completed", 110, {"plan_item_index": 0}),
    ])

    def event(index, event_type, offset, *, plan_item_index=None, local_set_id=None,
              payload=None):
        return {
            "event_id": _event_id(index), "workout_id": "w", "event_type": event_type,
            "plan_item_index": plan_item_index, "set_id": None,
            "local_set_id": local_set_id, "occurred_at": _stamp(offset),
            "received_at": _stamp(offset), "device_id": "phone", "source": "ios",
            "payload": payload or {},
        }

    expected = {
        "workout_id": "w",
        "status": "completed",
        "started_at": _stamp(0),
        "ended_at": _stamp(600),
        "total_elapsed_s": 600.0,
        "events": [
            event(0, "exercise_started", 5, plan_item_index=0),
            event(1, "set_started", 10, local_set_id="s1"),
            event(2, "set_completed", 40, local_set_id="s1"),
            event(3, "rest_started", 45, payload={"prescribed_rest_s": 60}),
            event(4, "rest_completed", 105),
            event(5, "exercise_completed", 110, plan_item_index=0),
        ],
        "sets": [{
            "set_id": None, "local_set_id": "s1", "plan_item_index": None,
            "started_at": _stamp(10), "completed_at": _stamp(40), "duration_s": 30.0,
        }],
        "rests": [{
            "started_at": _stamp(45), "prescribed_rest_s": 60, "plan_item_index": None,
            "ended_at": _stamp(105), "actual_rest_s": 60.0, "outcome": "completed",
            "deviation_s": 0.0, "deviation_pct": 0.0,
        }],
        "exercises": [{
            "plan_item_index": 0, "started_at": _stamp(5), "ended_at": _stamp(110),
            "duration_s": 105.0,
        }],
        "summary": {
            "active_lifting_s": 30.0, "recorded_recovery_s": 60.0,
            "exercise_transition_s": 0, "unclassified_s": 510.0,
            "total_elapsed_s": 600.0,
        },
        "data_quality": {
            "event_count": 6, "set_started_events": 1, "set_completed_events": 1,
            "rest_started_events": 1, "rest_ended_events": 1,
            "exercise_started_events": 1, "exercise_completed_events": 1,
            "sets_with_duration": 1, "rests_with_actual": 1,
            "rests_without_prescribed": 0, "workout_has_end": True,
        },
    }
    assert result == expected
    assert json.dumps(result, sort_keys=True) == json.dumps(expected, sort_keys=True)

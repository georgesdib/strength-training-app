"""Append-only workout execution telemetry and read-only execution analytics.

Execution events are observational. They do not create or modify workout sets, prescriptions,
e1RM, volume or readiness. workout_set remains the canonical performed-set record and
workout_event remains the server mutation/audit stream.
"""

from __future__ import annotations

import datetime
import json
import uuid
from typing import Any

from strength_coach.store import ios_workflow

EVENT_TYPES = {
    "set_started", "set_completed",
    "rest_started", "rest_completed", "rest_skipped", "rest_extended",
    "exercise_started", "exercise_completed",
    "workout_paused", "workout_resumed",
}
MAX_EVENTS = 100
MAX_PAYLOAD_BYTES = 8192


def _error(status: int, code: str, message: str, **kwargs) -> ios_workflow.IOSWorkflowError:
    return ios_workflow.IOSWorkflowError(status, code, message, **kwargs)


def _parse_timestamp(value: str, field: str) -> datetime.datetime:
    try:
        parsed = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise _error(400, "validation_failed", f"{field} must be ISO-8601") from exc
    if parsed.tzinfo is None:
        raise _error(400, "validation_failed", f"{field} must include a timezone")
    return parsed.astimezone(datetime.UTC)


def _canonical_json(value: dict[str, Any]) -> str:
    return json.dumps(value, separators=(",", ":"), sort_keys=True)


def _workout_row(conn, workout_id: str):
    return conn.execute(
        "SELECT * FROM workout_session WHERE workout_id = ?", (workout_id,)
    ).fetchone()


def _owns_workout(
    conn, workout_id: str, device_id: str, *,
    preserved_pairing: str | None = None,
) -> bool:
    """Whether `device_id` may write this workout's execution events.

    The recording owner (or a legacy ownerless session) always may. Preserved replay adds the
    current device of a new pairing when the header names the pairing whose plan this workout
    belongs to, so work recorded before a credential wipe can still be committed afterwards.
    """
    row = conn.execute(
        "SELECT 1 FROM workout_session "
        "WHERE workout_id = ? AND (owner_device_id = ? OR owner_device_id IS NULL) "
        "LIMIT 1",
        (workout_id, device_id),
    ).fetchone()
    if row is not None:
        return True
    if not preserved_pairing:
        return False
    return conn.execute(
        "SELECT 1 FROM ios_issued_plan "
        "WHERE workout_id = ? AND pairing_device_id = ? LIMIT 1",
        (workout_id, str(preserved_pairing)),
    ).fetchone() is not None


def _validate_payload(event_type: str, raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise _error(400, "validation_failed", "payload must be an object")
    encoded = _canonical_json(raw)
    if len(encoded.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise _error(400, "validation_failed", "payload is too large")
    if event_type == "rest_started":
        value = raw.get("prescribed_rest_s")
        if value is not None:
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not 0 <= value <= 3600
                    or (isinstance(value, float) and not value.is_integer())):
                raise _error(400, "validation_failed", "prescribed_rest_s must be 0-3600")
            raw["prescribed_rest_s"] = int(value)
    if event_type == "rest_extended":
        value = raw.get("added_s")
        if value is not None:
            if (isinstance(value, bool) or not isinstance(value, (int, float))
                    or not 1 <= value <= 3600
                    or (isinstance(value, float) and not value.is_integer())):
                raise _error(400, "validation_failed", "added_s must be 1-3600")
            raw["added_s"] = int(value)
    if event_type in {"workout_paused", "workout_resumed"}:
        reason = raw.get("reason")
        if reason is not None and (not isinstance(reason, str) or len(reason) > 200):
            raise _error(400, "validation_failed", "reason must be a short string")
    return raw


def record_events(
    conn, *, workout_id: str, device_id: str, events: Any,
    preserved_pairing: str | None = None,
) -> dict[str, Any]:
    """Append telemetry events; `preserved_pairing` is the validated X-Preserved-Pairing id."""
    if not isinstance(events, list) or not 1 <= len(events) <= MAX_EVENTS:
        raise _error(400, "validation_failed", f"events must contain 1-{MAX_EVENTS} items")
    workout = _workout_row(conn, workout_id)
    if workout is None or not _owns_workout(
        conn, workout_id, device_id, preserved_pairing=preserved_pairing
    ):
        raise _error(404, "workout_not_found", "workout not found")
    started = _parse_timestamp(str(workout["started_at"]), "workout.started_at")
    ended = (
        _parse_timestamp(str(workout["ended_at"]), "workout.ended_at")
        if workout["ended_at"] else None
    )
    now = datetime.datetime.now(datetime.UTC)
    accepted: list[str] = []
    duplicates: list[str] = []
    seen: set[str] = set()
    for index, raw in enumerate(events):
        if not isinstance(raw, dict):
            raise _error(400, "validation_failed", f"events[{index}] must be an object")
        unknown = sorted(set(raw) - {
            "event_id", "event_type", "plan_item_index", "set_id",
            "local_set_id", "occurred_at", "payload",
        })
        if unknown:
            raise _error(
                400, "unknown_field",
                f"unknown event field(s): {', '.join(unknown)}",
                fields={key: "not accepted" for key in unknown},
            )
        event_id = raw.get("event_id")
        try:
            parsed_id = uuid.UUID(str(event_id))
        except (TypeError, ValueError, AttributeError) as exc:
            raise _error(400, "validation_failed", f"events[{index}].event_id must be a UUID") from exc
        event_id = str(parsed_id)
        if event_id in seen:
            raise _error(409, "event_conflict", "duplicate event_id in batch")
        seen.add(event_id)
        event_type = raw.get("event_type")
        if event_type not in EVENT_TYPES:
            raise _error(400, "validation_failed", f"events[{index}].event_type is not supported")
        occurred = _parse_timestamp(
            str(raw.get("occurred_at") or ""), f"events[{index}].occurred_at"
        )
        if occurred < started - datetime.timedelta(seconds=2):
            raise _error(409, "timestamp_out_of_bounds", "event predates the workout")
        if occurred > now + datetime.timedelta(minutes=5):
            raise _error(409, "timestamp_out_of_bounds", "event is too far in the future")
        if ended is not None and occurred > ended + datetime.timedelta(seconds=2):
            raise _error(409, "timestamp_out_of_bounds", "event postdates the workout")
        if workout["status"] != "in_progress" and ended is None:
            raise _error(409, "workout_not_active", "workout has no end timestamp")
        plan_item_index = raw.get("plan_item_index")
        if plan_item_index is not None and (
            isinstance(plan_item_index, bool) or not isinstance(plan_item_index, int)
            or plan_item_index < 0
        ):
            raise _error(400, "validation_failed", "plan_item_index must be non-negative")
        set_id = raw.get("set_id")
        if set_id is not None:
            if isinstance(set_id, bool) or not isinstance(set_id, int) or set_id < 1:
                raise _error(400, "validation_failed", "set_id must be a positive integer")
            exists = conn.execute(
                "SELECT 1 FROM workout_set WHERE workout_id = ? AND set_id = ?",
                (workout_id, set_id),
            ).fetchone()
            if exists is None:
                raise _error(409, "set_not_found", "set does not belong to this workout")
        local_set_id = raw.get("local_set_id")
        if local_set_id is not None and (
            not isinstance(local_set_id, str) or not local_set_id or len(local_set_id) > 64
        ):
            raise _error(400, "validation_failed", "local_set_id must be a short string")
        payload = _validate_payload(str(event_type), raw.get("payload"))
        payload_json = _canonical_json(payload)
        existing = conn.execute(
            "SELECT * FROM workout_execution_event WHERE event_id = ?", (event_id,)
        ).fetchone()
        if existing is not None:
            # A preserved replay may arrive from a replacement device under the same event id;
            # the stored event keeps its original committer, and the identical payload is a
            # duplicate rather than a conflict.
            same = (
                existing["workout_id"] == workout_id
                and existing["event_type"] == event_type
                and _parse_timestamp(
                    str(existing["occurred_at"]), "stored occurred_at"
                ) == occurred
                and existing["plan_item_index"] == plan_item_index
                and existing["set_id"] == set_id
                and existing["local_set_id"] == local_set_id
                and existing["payload_json"] == payload_json
            )
            if not same:
                raise _error(409, "event_conflict", "event_id was already used for different data")
            duplicates.append(event_id)
            continue
        conn.execute(
            "INSERT INTO workout_execution_event "
            "(event_id, workout_id, event_type, plan_item_index, set_id, local_set_id, "
            " occurred_at, received_at, device_id, source, payload_json) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'ios', ?)",
            (
                event_id, workout_id, event_type, plan_item_index, set_id, local_set_id,
                occurred.isoformat(timespec="microseconds"),
                now.isoformat(), device_id, payload_json,
            ),
        )
        accepted.append(event_id)
    return {
        "workout_id": workout_id,
        "accepted": accepted,
        "duplicates": duplicates,
        "received_at": now.isoformat(),
    }


def _seconds(
    start: str, end: str,
    pauses: list[tuple[float, float]] | tuple[tuple[float, float], ...] = (),
) -> float | None:
    """Wall-clock seconds between two timestamps, less any paused overlap."""
    try:
        start_dt = _parse_timestamp(start, "start")
        end_dt = _parse_timestamp(end, "end")
    except ios_workflow.IOSWorkflowError:
        return None
    value = (end_dt - start_dt).total_seconds()
    if value < 0:
        return None
    if pauses:
        start_ts, end_ts = start_dt.timestamp(), end_dt.timestamp()
        value -= sum(
            max(0.0, min(end_ts, pause_end) - max(start_ts, pause_start))
            for pause_start, pause_end in pauses
        )
    return round(max(0.0, value), 3)


def _exercise_key(event: dict[str, Any]) -> str:
    """Identify the exercise an event belongs to, so supersets may overlap.

    `plan_item_index` is the plan position; an off-plan exercise has none, so the payload's
    `exercise_id` identifies it instead. An event that carries neither keeps a unique key and
    is simply never paired.
    """
    index = event.get("plan_item_index")
    if index is not None:
        return f"item:{index}"
    payload = event.get("payload") or {}
    exercise = payload.get("exercise_id")
    if isinstance(exercise, str) and exercise:
        return f"exercise:{exercise}"
    return f"event:{event['event_id']}"


def _merge(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        if start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _pause_state(
    events: list[dict[str, Any]],
    started: datetime.datetime,
    ended: datetime.datetime,
) -> dict[str, Any]:
    """Extract paused intervals from the pause/resume sequence.

    Pause is a state, not a counter: the first `workout_paused` opens an interval and the
    next `workout_resumed` closes it. A repeated pause while already paused and a resume
    with no open pause are malformed sequence events — counted for data quality and ignored
    for arithmetic, so a duplicated emission cannot extend or invent paused time. A pause
    still open at the end extends to `ended` (the workout end, or now for a workout still
    in progress) and is flagged unclosed rather than discarded. Intervals are clipped to
    the workout span and union-merged, so overlapping paused time counts once.
    """
    intervals: list[tuple[float, float]] = []
    open_since: float | None = None
    paused_events = 0
    resumed_events = 0
    malformed = 0
    for event in events:
        event_type = str(event["event_type"])
        if event_type not in {"workout_paused", "workout_resumed"}:
            continue
        occurred = _parse_timestamp(
            str(event["occurred_at"]), "stored occurred_at"
        ).timestamp()
        if event_type == "workout_paused":
            paused_events += 1
            if open_since is not None:
                malformed += 1
            else:
                open_since = occurred
        else:
            resumed_events += 1
            if open_since is None:
                malformed += 1
            else:
                intervals.append((open_since, occurred))
                open_since = None
    unclosed = open_since is not None
    if open_since is not None:
        intervals.append((open_since, ended.timestamp()))
    low = started.timestamp()
    high = max(low, ended.timestamp())
    clipped = [
        (max(low, start), min(high, end))
        for start, end in intervals
        if min(high, end) > max(low, start)
    ]
    merged = _merge(clipped)
    return {
        "has_events": bool(paused_events or resumed_events),
        "intervals": merged,
        "paused_s": sum(end - start for start, end in merged),
        "workout_paused_events": paused_events,
        "workout_resumed_events": resumed_events,
        "unclosed_pause": unclosed,
        "malformed_pause_resume_events": malformed,
    }


def _subtract_pauses(
    intervals: list[tuple[float, float]],
    pauses: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    """Remove paused time from each interval, splitting around a pause where needed."""
    if not pauses:
        return intervals
    result: list[tuple[float, float]] = []
    for start, end in intervals:
        segments = [(start, end)]
        for pause_start, pause_end in pauses:
            remaining: list[tuple[float, float]] = []
            for seg_start, seg_end in segments:
                if pause_end <= seg_start or pause_start >= seg_end:
                    remaining.append((seg_start, seg_end))
                    continue
                if pause_start > seg_start:
                    remaining.append((seg_start, pause_start))
                if pause_end < seg_end:
                    remaining.append((pause_end, seg_end))
            segments = remaining
        result.extend(segments)
    return result


def analytics(
    conn, workout_id: str, device_id: str | None = None, *,
    require_owner: bool = True,
) -> dict[str, Any] | None:
    """Derive the observational timing of one workout from its appended events.

    A set's duration is its start/completion pair; a rest's is its start and deliberate end,
    with the prescribed interval from the start payload (plus any extensions). Exercise
    intervals may legitimately overlap for supersets. The summary merges all intervals so an
    overlap is counted once, and anything left over is unclassified rather than guessed.
    Paused time (see `_pause_state`) is excluded from set, rest and exercise durations and
    from the timing split: `total_elapsed_s` stays the wall-clock span, while `paused_s`
    and `active_elapsed_s` (= total - paused) are reported alongside it and the timing
    categories sum to `active_elapsed_s`. Those fields, and the pause data-quality fields,
    appear only when the workout has a pause or resume event, so a legacy workout with
    neither produces exactly the output it produced before pause semantics existed.
    Attribution is strictly observational: this never creates or edits a performed set.
    """
    workout = _workout_row(conn, workout_id)
    if workout is None:
        return None
    if require_owner and (not device_id or not _owns_workout(conn, workout_id, device_id)):
        return None
    events = _load_execution_events(conn, workout_id)
    started = _parse_timestamp(str(workout["started_at"]), "started_at")
    ended = (
        _parse_timestamp(str(workout["ended_at"]), "ended_at")
        if workout["ended_at"] else datetime.datetime.now(datetime.UTC)
    )
    total = max(0.0, (ended - started).total_seconds())
    pause = _pause_state(events, started, ended)
    sets, rests, exercises = _pair_execution_events(events, pause["intervals"])
    result: dict[str, Any] = {
        "workout_id": workout_id,
        "status": workout["status"],
        "started_at": workout["started_at"],
        "ended_at": workout["ended_at"],
        "total_elapsed_s": round(total, 3),
    }
    if pause["has_events"]:
        result["paused_s"] = round(pause["paused_s"], 3)
        result["active_elapsed_s"] = round(total - pause["paused_s"], 3)
    result.update({
        "events": events,
        "sets": sets,
        "rests": rests,
        "exercises": exercises,
        "summary": _timing_summary(total, sets, rests, exercises, pause),
        "data_quality": _data_quality(workout, events, sets, rests, pause),
    })
    return result


def _load_execution_events(conn, workout_id: str) -> list[dict[str, Any]]:
    """Read one workout's events in timeline order and decode their payloads.

    Ordering by occurred_at, then received_at and event_id, makes the pairing deterministic
    even when two devices delivered events out of order.
    """
    events = []
    for row in conn.execute(
        "SELECT * FROM workout_execution_event WHERE workout_id = ?",
        (workout_id,),
    ):
        item = dict(row)
        item["payload"] = json.loads(item.pop("payload_json") or "{}")
        events.append(item)
    # Compare parsed UTC datetimes in Python rather than lexical ISO strings or
    # SQLite julianday floats (whose precision is coarser than event timestamps).
    events.sort(key=lambda item: (
        _parse_timestamp(str(item["occurred_at"]), "stored occurred_at"),
        str(item["received_at"]),
        str(item["event_id"]),
    ))
    return events


def _pair_execution_events(
    events: list[dict[str, Any]],
    pauses: list[tuple[float, float]] | tuple[tuple[float, float], ...] = (),
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Pair starts with deliberate ends to derive set, rest and exercise intervals.

    A set is keyed by local id (falling back to the server id), so a replayed event pair
    remains one set. Only one rest can be open at a time; a new rest_started closes the
    previous interval without inventing an end. Exercises are keyed by slot or exercise id,
    so superset members may overlap. Derived durations exclude any paused overlap, so a
    pause during a set, rest or exercise does not inflate that interval; a rest's deviation
    is likewise measured against its unpaused actual.
    """
    sets: list[dict[str, Any]] = []
    open_sets: dict[str, dict[str, Any]] = {}
    rests: list[dict[str, Any]] = []
    open_rest: dict[str, Any] | None = None
    exercises: list[dict[str, Any]] = []
    # Keyed by exercise so two exercises may be open at once (supersets). The client that
    # records a superset starts each member at its own first set and ends each at its own end,
    # so the intervals legitimately overlap and a single "currently open" slot would discard one.
    open_exercises: dict[str, dict[str, Any]] = {}

    for event in events:
        event_type = str(event["event_type"])
        occurred = str(event["occurred_at"])
        identity = event.get("local_set_id") or str(event.get("set_id") or "")
        if event_type == "set_started":
            key = identity or f"event:{event['event_id']}"
            open_sets[key] = {
                "set_id": event.get("set_id"),
                "local_set_id": event.get("local_set_id"),
                "plan_item_index": event.get("plan_item_index"),
                "started_at": occurred,
            }
        elif event_type == "set_completed":
            key = identity or f"event:{event['event_id']}"
            start = open_sets.pop(key, None)
            if start is not None:
                duration = _seconds(start["started_at"], occurred, pauses)
                if duration is not None:
                    sets.append({
                        **start,
                        "completed_at": occurred,
                        "duration_s": duration,
                    })
        elif event_type == "rest_started":
            # A second start without an end means the first interval was never closed here;
            # discard it rather than pairing it with the wrong terminal event.
            if open_rest is not None:
                open_rest = None
            payload = event.get("payload") or {}
            prescribed = payload.get("prescribed_rest_s")
            open_rest = {
                "started_at": occurred,
                "prescribed_rest_s": prescribed,
                "plan_item_index": event.get("plan_item_index"),
            }
        elif event_type in {"rest_completed", "rest_skipped"} and open_rest is not None:
            duration = _seconds(open_rest["started_at"], occurred, pauses)
            if duration is not None:
                prescribed = open_rest.get("prescribed_rest_s")
                rests.append({
                    **open_rest,
                    "ended_at": occurred,
                    "actual_rest_s": duration,
                    "outcome": "skipped" if event_type == "rest_skipped" else "completed",
                    "deviation_s": (
                        round(duration - prescribed, 3)
                        if isinstance(prescribed, (int, float)) else None
                    ),
                    "deviation_pct": (
                        round((duration - prescribed) / prescribed * 100, 1)
                        if isinstance(prescribed, (int, float)) and prescribed > 0 else None
                    ),
                })
            open_rest = None
        elif event_type == "rest_extended" and open_rest is not None:
            payload = event.get("payload") or {}
            added = payload.get("added_s")
            if isinstance(added, int) and not isinstance(added, bool):
                current = open_rest.get("prescribed_rest_s")
                if isinstance(current, int):
                    open_rest["prescribed_rest_s"] = current + added
        elif event_type == "exercise_started":
            open_exercises[_exercise_key(event)] = {
                "plan_item_index": event.get("plan_item_index"),
                "started_at": occurred,
            }
        elif event_type == "exercise_completed":
            start = open_exercises.pop(_exercise_key(event), None)
            if start is not None:
                duration = _seconds(start["started_at"], occurred, pauses)
                if duration is not None:
                    exercises.append({
                        **start,
                        "ended_at": occurred,
                        "duration_s": duration,
                    })
    return sets, rests, exercises


def _timing_summary(
    total: float,
    sets: list[dict[str, Any]],
    rests: list[dict[str, Any]],
    exercises: list[dict[str, Any]],
    pause: dict[str, Any] | None = None,
) -> dict[str, float]:
    """Merge the derived intervals into active, recovery, transition and unclassified time.

    Intervals are union-merged per category so overlapping supersets are counted once. Any
    elapsed time not covered by a merged interval is reported as unclassified, never assigned
    to the nearest category. Paused time is subtracted from every category interval first,
    so the categories sum to `active_elapsed_s` (wall-clock `total_elapsed_s` less
    `paused_s`) rather than to the wall-clock span.
    """
    pauses = pause["intervals"] if pause else []
    paused_s = pause["paused_s"] if pause else 0.0
    # Completion order is not start order once two exercises overlap, so order the timeline
    # before deriving the gaps between exercises.
    exercises.sort(key=lambda item: _parse_timestamp(item["started_at"], "started_at"))
    active_intervals = [
        (_parse_timestamp(item["started_at"], "started_at").timestamp(),
         _parse_timestamp(item["completed_at"], "completed_at").timestamp())
        for item in sets
    ]
    rest_intervals = [
        (_parse_timestamp(item["started_at"], "started_at").timestamp(),
         _parse_timestamp(item["ended_at"], "ended_at").timestamp())
        for item in rests
    ]
    transition_intervals = []
    for previous, current in zip(exercises, exercises[1:], strict=False):
        start = _parse_timestamp(previous["ended_at"], "ended_at").timestamp()
        end = _parse_timestamp(current["started_at"], "started_at").timestamp()
        if end > start:
            transition_intervals.append((start, end))
    active_intervals = _subtract_pauses(active_intervals, pauses)
    rest_intervals = _subtract_pauses(rest_intervals, pauses)
    transition_intervals = _subtract_pauses(transition_intervals, pauses)
    active = sum(end - start for start, end in _merge(active_intervals))
    recovery = sum(end - start for start, end in _merge(rest_intervals))
    transitions = sum(end - start for start, end in _merge(transition_intervals))
    counted = _merge(active_intervals + rest_intervals + transition_intervals)
    counted_total = sum(end - start for start, end in counted)
    summary = {
        "active_lifting_s": round(active, 3),
        "recorded_recovery_s": round(recovery, 3),
        "exercise_transition_s": round(transitions, 3),
        "unclassified_s": round(max(0.0, total - paused_s - counted_total), 3),
        "total_elapsed_s": round(total, 3),
    }
    if pause and pause["has_events"]:
        summary["paused_s"] = round(paused_s, 3)
        summary["active_elapsed_s"] = round(total - paused_s, 3)
    return summary


def _data_quality(
    workout,
    events: list[dict[str, Any]],
    sets: list[dict[str, Any]],
    rests: list[dict[str, Any]],
    pause: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Report event coverage so missing pairs are visible instead of silently inferred.

    A start without an end is not repaired: the counts and the measurable-duration totals
    let the caller see that coverage is partial. Pause coverage is reported the same way —
    pause/resume counts, whether a pause was left unclosed at the workout end, and how
    many pause/resume events were malformed sequence (a repeated pause or an unmatched
    resume, both ignored for arithmetic) — but only when such an event exists, so legacy
    output is unchanged.
    """
    quality = {
        "event_count": len(events),
        "set_started_events": sum(
            1 for item in events if item["event_type"] == "set_started"
        ),
        "set_completed_events": sum(
            1 for item in events if item["event_type"] == "set_completed"
        ),
        "rest_started_events": sum(
            1 for item in events if item["event_type"] == "rest_started"
        ),
        "rest_ended_events": sum(
            1 for item in events
            if item["event_type"] in {"rest_completed", "rest_skipped"}
        ),
        "exercise_started_events": sum(
            1 for item in events if item["event_type"] == "exercise_started"
        ),
        "exercise_completed_events": sum(
            1 for item in events if item["event_type"] == "exercise_completed"
        ),
        "sets_with_duration": len(sets),
        "rests_with_actual": len(rests),
        "rests_without_prescribed": sum(
            1 for item in rests if item.get("prescribed_rest_s") is None
        ),
        "workout_has_end": workout["ended_at"] is not None,
    }
    if pause and pause["has_events"]:
        quality.update({
            "workout_paused_events": pause["workout_paused_events"],
            "workout_resumed_events": pause["workout_resumed_events"],
            "unclosed_pause": pause["unclosed_pause"],
            "malformed_pause_resume_events": pause["malformed_pause_resume_events"],
        })
    return quality

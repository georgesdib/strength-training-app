"""Live workout session: the link between a prescription snapshot and actual sets.

The prescription is immutable. A workout copies its plan so a later regeneration cannot rewrite
what the athlete saw when they started. Actual sets are append-only; removal is an event, not a
delete, so the audit trail survives an in-session correction.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import json
import math
import sqlite3
import uuid
from collections.abc import Mapping
from typing import Any, cast

import pandas as pd

from strength_coach import adherence, reconciliation, settings_profile
from strength_coach.analytics import core as derived_core
from strength_coach.analytics import revision as analytics_revision
from strength_coach.domain import load as load_mod
from strength_coach.domain.plan_identity import item_identity as _item_identity
from strength_coach.domain.plan_identity import row_plan_identity
from strength_coach.features import comparisons as comparisons_feature
from strength_coach.features import demands as demands_feature
from strength_coach.features import dwell as dwell_feature
from strength_coach.features import e1rm_calibration as e1rm_calibration_feature
from strength_coach.features import e1rm_decay as e1rm_decay_feature
from strength_coach.features import e1rm_source as e1rm_source_feature
from strength_coach.features import (
    heavy_spinal,
    monitoring,
    residual,
    strength_observations,
    vbt_analysis,
)
from strength_coach.features import measurements as measurements_feature
from strength_coach.features import relative_strength as relative_strength_feature
from strength_coach.features import session_feedback as session_feedback_feature
from strength_coach.features.evidence import EvidenceItem, make_source_fingerprint
from strength_coach.prescribe import config as prescribe_config
from strength_coach.prescribe import constraints as constraints_mod
from strength_coach.prescribe import minimum_session as minimum_session_mod
from strength_coach.prescribe import session_identity
from strength_coach.prescribe.models import validate_plan_items
from strength_coach.rules import RuleContext, load_document, registry
from strength_coach.store import db, queries, repositories
from strength_coach.utils import exercises


def _now() -> str:
    return dt.datetime.now(dt.UTC).isoformat(timespec="seconds")


def _normalise_started_at(value: str) -> str:
    """A client-supplied start, accepted only when it names an instant, stored as UTC.

    A naive value is refused rather than guessed: the plan bind already bounds the instant, and
    reading a local time as UTC here would silently move a late-night session to another date.
    """
    try:
        parsed = dt.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError) as exc:
        raise ValueError("started_at must be ISO-8601") from exc
    if parsed.tzinfo is None:
        raise ValueError("started_at must include a timezone")
    return parsed.astimezone(dt.UTC).isoformat(timespec="seconds")


def _parse(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    parsed = dt.datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed


def _plan(value: Any, *, allow_empty: bool = False) -> dict:
    if not isinstance(value, dict):
        raise ValueError("plan must be an object")
    items = value.get("items")
    if not isinstance(items, list):
        raise ValueError("plan.items must be a list")
    if not items and not allow_empty:
        raise ValueError("plan.items must be a non-empty list")
    validate_plan_items(items, where="plan")
    return value


def start(
    conn,
    *,
    for_date: str,
    plan: Mapping[str, Any],
    session_type: str | None = None,
    prescription_id: str | None = None,
    owner_device_id: str | None = None,
    note: str | None = None,
    workout_id: str | None = None,
    allow_concurrent: bool = False,
    started_at: str | None = None,
) -> dict:
    """Start a session, optionally under an execution id the client already holds.

    `workout_id` is how an offline start becomes the same workout when it reaches the server:
    the id comes from the issued plan, not from this call. Repeating it returns the running
    session instead of creating a second one. `allow_concurrent` exists because that session
    may already have been performed while another one was open (D1).
    """
    if workout_id is not None:
        try:
            workout_id = str(uuid.UUID(str(workout_id)))
        except (AttributeError, TypeError, ValueError) as exc:
            raise ValueError("workout_id must be a UUID") from exc
        existing = get(conn, workout_id)
        if existing is not None:
            if existing["status"] == "in_progress":
                return existing
            raise ValueError("that workout has already finished")
    if not allow_concurrent:
        active = active_workout(conn)
        if active is not None:
            raise ValueError("a workout is already in progress; end or abandon it first")
    resolved_type = str(session_type or (plan.get("session_type") if isinstance(plan, dict) else "") or "")
    pending = (
        (((plan.get("notes") if isinstance(plan, dict) else {}) or {})
         .get("resolver") or {})
        .get("pending_ratings") or []
    )
    if pending:
        raise ValueError(
            "rate the suggested exercise(s) before starting: " + ", ".join(map(str, pending))
        )
    # A stored constraint that refuses an item is not advice to weigh up: the session would
    # train around a rule the athlete recorded (DEC-STATE-04).
    blocked = [
        str(issue)
        for issue in ((plan.get("issues") if isinstance(plan, dict) else None) or [])
        if str(issue).startswith("CONSTRAINT_VETO:")
    ]
    if blocked:
        refused = sorted({issue.split(":", 2)[1] for issue in blocked})
        raise ValueError(
            "a recorded constraint blocks this session: " + ", ".join(refused)
        )
    plan_data = _plan(plan, allow_empty=session_identity.is_technique(resolved_type))
    # The frozen issue list is what the engine knew when the plan was built. A constraint
    # recorded after that build is not in it, so the shared server-side start re-evaluates the
    # recorded rules for every route, web as well as iOS. A stale plan is refused rather than
    # silently rebuilt: the issued prescription stays the record of what was planned.
    # Only constraints and suitability are re-checked here. `executable == false` is *not* a
    # start blocker: an unresolved load is deliberately permitted by the resolver policy.
    report = constraints_mod.evaluate(
        conn,
        [
            str(item.get("exercise_id"))
            for item in plan_data.get("items") or []
            if isinstance(item, dict) and item.get("exercise_id")
        ],
        as_of=for_date,
    )
    if report.vetoes:
        refused = sorted({exercise_id for exercise_id, _reason in report.vetoes})
        raise ValueError(
            "a recorded constraint blocks this session: " + ", ".join(refused)
        )
    # Readiness is no longer captured. A supplied snapshot contributes only bodyweight, which
    # is a load basis, never preparedness; other fields are ignored.
    # The only stored context is the bodyweight basis for bodyweight movements, read from
    # the measurement log. No preparedness snapshot is accepted or stored.
    readiness_data: dict[str, float] = {}
    bodyweight = measurements_feature.latest_value(
        conn, metric_key="bodyweight_kg", on_or_before=for_date
    )
    if bodyweight is not None:
        readiness_data["bodyweight_kg"] = bodyweight
    if not (
        resolved_type in session_identity.ORIGINAL_TYPES
        or session_identity.is_volume_fill(resolved_type)
        or session_identity.is_technique(resolved_type)
    ):
        raise ValueError(
            "plan.session_type must be a normal type, volume_fill_<original> or technique"
        )
    workout_id = workout_id or str(uuid.uuid4())
    started_at = _normalise_started_at(started_at) if started_at else _now()
    conn.execute(
        """
        INSERT INTO workout_session
            (workout_id, prescription_id, for_date, session_type, status,
             plan_json, readiness_json, started_at, notes, owner_device_id,
             plan_revision, last_activity_at)
        VALUES (?, ?, ?, ?, 'in_progress', ?, ?, ?, ?, ?, 0, ?)
        """,
        (
            workout_id, prescription_id, for_date, resolved_type,
            json.dumps(plan_data, separators=(",", ":")),
            json.dumps(readiness_data, separators=(",", ":")),
            started_at, note, owner_device_id, started_at,
        ),
    )
    _event(conn, workout_id, "start", {"readiness": readiness_data})
    return _get_required(conn, workout_id)


# Session types a manually recovered workout may carry: every type an issued plan can
# resolve to, plus "unknown" when the plan row is gone and the client never captured
# one. "unknown" counts as performed training but has no rotation family, so it never
# steers the next session type.
MANUAL_RECOVERY_SESSION_TYPES = frozenset({
    *session_identity.ORIGINAL_TYPES,
    *(f"{session_identity.VOLUME_FILL_PREFIX}{name}"
      for name in session_identity.ORIGINAL_TYPES),
    session_identity.TECHNIQUE,
    session_identity.ACCESSORY,
    "unknown",
})


def start_manual_recovery(
    conn,
    *,
    for_date: str,
    session_type: str,
    started_at: str,
    owner_device_id: str,
    recovered_from_issued_plan_id: str,
    recovered_execution_id: str,
    recovery_payload_hash: str,
) -> dict:
    """Insert the in-progress shell a manual recovery is then filled into.

    The refused plan is never consumed, bound or mutated: the recovered session gets a
    fresh workout_id (never the refused execution_id, so a landed start can never be
    duplicated), an empty plan snapshot (no prescription claim survives recovery),
    no prescription row, and the committing phone as owner. Readiness is the same
    bodyweight-only server-side snapshot an ordinary start records. The caller adds
    the performed sets, form ratings and finish inside the same transaction, so a
    failure anywhere leaves no partial session. No constraint veto runs here: the
    work already happened, and refusing to record it would lose training.
    """
    if session_type not in MANUAL_RECOVERY_SESSION_TYPES:
        raise ValueError("session_type is not a recoverable session type")
    workout_id = str(uuid.uuid4())
    started = _normalise_started_at(started_at)
    readiness_data: dict[str, float] = {}
    bodyweight = measurements_feature.latest_value(
        conn, metric_key="bodyweight_kg", on_or_before=for_date
    )
    if bodyweight is not None:
        readiness_data["bodyweight_kg"] = bodyweight
    conn.execute(
        """
        INSERT INTO workout_session
            (workout_id, prescription_id, for_date, session_type, status,
             plan_json, readiness_json, started_at, notes, owner_device_id,
             plan_revision, last_activity_at, provenance,
             recovered_from_issued_plan_id, recovered_execution_id,
             recovery_payload_hash)
        VALUES (?, NULL, ?, ?, 'in_progress', ?, ?, ?, NULL, ?, 0, ?,
                'manual_recovery', ?, ?, ?)
        """,
        (
            workout_id, for_date, session_type,
            json.dumps({"items": []}, separators=(",", ":")),
            json.dumps(readiness_data, separators=(",", ":")),
            started, owner_device_id, started,
            recovered_from_issued_plan_id, recovered_execution_id,
            recovery_payload_hash,
        ),
    )
    _event(conn, workout_id, "start", {
        "readiness": readiness_data,
        "provenance": "manual_recovery",
        "recovered_from_issued_plan_id": recovered_from_issued_plan_id,
        "recovered_execution_id": recovered_execution_id,
    })
    return _get_required(conn, workout_id)


def record_manual_recovery_audit(conn, workout_id: str, payload: dict) -> None:
    """Append the manual_recovery audit event naming the refused plan and provenance.

    The event is the durable record of why this session exists without a consumed
    plan: claimed refusal, server-recomputed reasons, preserved pairing, origin
    devices, source operation ids, stripped plan attributions and the audit-only
    execution changes the client captured.
    """
    _event(conn, workout_id, "manual_recovery", payload)


def active_workout(conn) -> dict | None:
    row = conn.execute(
        "SELECT workout_id FROM workout_session WHERE status = 'in_progress' "
        "ORDER BY started_at DESC LIMIT 1"
    ).fetchone()
    return get(conn, row["workout_id"]) if row else None


def _get_required(conn, workout_id: str) -> dict:
    """The stored workout view; mutating callers require it to exist."""
    data = get(conn, workout_id)
    assert data is not None
    return data


def get(conn, workout_id: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM workout_session WHERE workout_id = ?", (workout_id,)
    ).fetchone()
    if row is None:
        return None
    data = dict(row)
    # The recovery payload hash is a duplicate-detection record, not API surface.
    data.pop("recovery_payload_hash", None)
    original = json.loads(data.pop("plan_json"))
    modified_raw = data.pop("plan_modified_json", None)
    modified = json.loads(modified_raw) if modified_raw else original
    data["original_plan"] = original
    data["plan"] = modified
    data["plan_modified"] = bool(modified_raw)
    data["readiness"] = json.loads(data.pop("readiness_json"))
    data["sets"] = _sets(conn, workout_id)
    data["forms"] = _form_ratings(conn, workout_id)
    # The API names the stable plan-item identity plan_item_index; the stored column is
    # prescription_item_index. Expose both so existing web consumers keep the column name and
    # the iOS client can decode the documented API field.
    for row in data["sets"]:
        row.setdefault("plan_item_index", row.get("prescription_item_index"))
    rep_state = _current_reps(conn, workout_id)
    for row in data["sets"]:
        detail = rep_state.get(int(row["set_id"]))
        detail = detail if detail and detail.get("reps") else None
        row["reps_detail"] = detail
        row["rep_summary"] = _rep_summary(detail["reps"]) if detail else None
    data["elapsed_seconds"] = _elapsed(data)
    data["comparison"] = _comparison(data)
    data["original_comparison"] = _comparison({**data, "plan": original}, original=True)
    data["minimum_session"] = _minimum_session_summary(data)
    if data["status"] == "in_progress":
        data["vbt"] = vbt_analysis.active_feedback(data)
    elif data["status"] == "completed":
        # Completed analysis must use corrected clean_set leaf rows, not the live workout_set
        # draft, and the latest set-mean override when one exists. A voided session is excluded
        # from analysis rather than silently retaining a stale comparison.
        voided = conn.execute(
            "SELECT voided FROM session WHERE session_id = ?", (workout_id,)
        ).fetchone()
        if voided is not None and int(voided["voided"] or 0):
            data["vbt"] = vbt_analysis.unavailable("session_voided")
        else:
            data["vbt"] = vbt_analysis.completed(
                data,
                queries.session_clean_sets(conn, workout_id),
                overrides=queries.session_vbt_overrides(conn, workout_id),
            )
    return data


def live_stats(conn, workout_id: str) -> dict[str, Any]:
    """Display-only running totals for a workout's frozen plan and logged sets.

    This is not adherence, a prescription decision or a completed-session metric: it reads
    the same comparison and draft sets the workout detail exposes. Missing values are
    excluded and counted separately, never treated as zero; no load-basis resolution is
    attempted before the session completes.
    """
    data = get(conn, workout_id)
    if data is None:
        raise ValueError("workout not found")
    plan_raw = data.get("plan")
    plan: Mapping[str, Any] = plan_raw if isinstance(plan_raw, dict) else {}
    comparison_raw = data.get("comparison")
    comparison: Mapping[str, Any] = (
        comparison_raw if isinstance(comparison_raw, dict) else {}
    )
    items = [
        row for row in (comparison.get("items") or []) if isinstance(row, Mapping)
    ]
    plan_items = [
        item for item in (plan.get("items") or []) if isinstance(item, Mapping)
    ]
    sets = [
        row for row in (data.get("sets") or []) if isinstance(row, Mapping)
    ]
    planned_sets = sum(max(0, int(item.get("sets") or 0)) for item in plan_items)
    completed_sets = sum(
        min(int(row.get("actual_sets") or 0), int(row.get("planned_sets") or 0))
        for row in items
    )
    reps_total = 0
    sets_with_reps = 0
    tonnage_total = 0.0
    sets_with_tonnage = 0
    rir_values: list[int] = []
    for row in sets:
        reps_raw = row.get("reps")
        load_raw = row.get("load_kg")
        if reps_raw is not None:
            reps_value = int(reps_raw)
            reps_total += reps_value
            sets_with_reps += 1
            if load_raw is not None:
                tonnage_total += float(load_raw) * reps_value
                sets_with_tonnage += 1
        rir_raw = row.get("rir")
        if rir_raw is not None:
            rir_values.append(int(rir_raw))
    notes_raw = plan.get("notes")
    notes: Mapping[str, Any] = notes_raw if isinstance(notes_raw, dict) else {}
    session_time_raw = notes.get("session_time")
    session_time: Mapping[str, Any] = (
        session_time_raw if isinstance(session_time_raw, dict) else {}
    )
    return {
        "status": data.get("status"),
        "elapsed_seconds": data.get("elapsed_seconds"),
        "planned_sets": planned_sets,
        "sets_logged": len(sets),
        "plan_sets_completed": completed_sets,
        "plan_sets_remaining": max(0, planned_sets - completed_sets),
        "plan_completion_pct": (
            round(100.0 * completed_sets / planned_sets, 1)
            if planned_sets else None
        ),
        "extra_sets": len(comparison.get("extra") or []),
        "total_reps": reps_total if sets_with_reps else None,
        "reps_missing_sets": len(sets) - sets_with_reps,
        "recorded_tonnage_kg": (
            round(tonnage_total, 1) if sets_with_tonnage else None
        ),
        "tonnage_missing_sets": len(sets) - sets_with_tonnage,
        "rir_recorded_sets": len(rir_values),
        "rir_average": (
            round(sum(rir_values) / len(rir_values), 1) if rir_values else None
        ),
        "estimated_minutes": session_time.get("estimated_minutes"),
        "planned_minutes": session_time.get("planned_minutes"),
        "per_exercise": [
            {
                "exercise_id": row.get("exercise_id"),
                "status": row.get("status"),
                "planned_sets": row.get("planned_sets"),
                "actual_sets": row.get("actual_sets"),
                "actual_reps": list(row.get("actual_reps") or []),
                "actual_load_kg": list(row.get("actual_load_kg") or []),
                "actual_rir": list(row.get("actual_rir") or []),
            }
            for row in items
        ],
    }


class WorkoutNotCompleted(ValueError):
    """A summary is available only after the workout has been materialised."""


class SetIndexConflict(ValueError):
    """A different set already occupies this exercise and set index."""


def _unavailable_dict(value) -> dict[str, Any]:
    return value.as_dict() if hasattr(value, "as_dict") else {"status": "unavailable"}


def _summary_value(value):
    return value.as_dict() if hasattr(value, "as_dict") else value


def _summary_session_exposures(conn, session_id: str) -> tuple[dict[int, str], list[dict[str, Any]]]:
    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT * FROM high_intensity_exposure WHERE session_id = ? "
            "ORDER BY performed_on, exposure_id",
            (str(session_id),),
        )
    ]
    linked = {
        int(row["set_id"]): str(row["kind"])
        for row in rows
        if row.get("set_id") is not None
    }
    return linked, rows


def _summary_is_power(exercise_id: str, entities: Mapping[str, Any], config) -> bool:
    return str(entities.get(exercise_id, {}).get("pattern") or "") == config.power_pattern


def _summary_ordinary_sets(
    frame: pd.DataFrame,
    *,
    excluded_set_kinds: Mapping[int, str],
    entities: Mapping[str, Any],
    config,
) -> pd.DataFrame:
    if frame is None or frame.empty:
        return frame
    work = frame[frame["is_working_set"].fillna(False).astype(bool)]
    if "set_id" in work.columns and excluded_set_kinds:
        work = work[~work["set_id"].astype(int).isin(set(excluded_set_kinds))]
    if not work.empty:
        work = work[
            ~work["exercise_id"].astype(str).map(
                lambda exercise_id: _summary_is_power(str(exercise_id), entities, config)
            )
        ]
    return work


def _summary_load_bases(
    conn,
    workout: Mapping[str, Any],
    sets: pd.DataFrame,
    entities: Mapping[str, Any],
    *,
    for_date: str,
    context: RuleContext,
) -> tuple[dict[str, float], dict[str, dict[str, Any]]]:
    """Plan provenance first; strict pre-session recomputation only when it is absent."""
    values: dict[str, float] = {}
    info: dict[str, dict[str, Any]] = {}
    plan_items = {
        str(item.get("exercise_id")): item
        for item in (workout.get("plan") or {}).get("items") or []
    }
    missing = []
    for exercise_id in sorted(
        set(plan_items) | set(sets["exercise_id"].astype(str)) if not sets.empty else set(plan_items)
    ):
        item = plan_items.get(exercise_id) or {}
        provenance = item.get("e1rm_kg")
        if provenance not in (None, "") and float(provenance) > 0:
            values[exercise_id] = float(provenance)
            info[exercise_id] = {
                "kg": round(float(provenance), 1),
                "source": "plan_snapshot",
                "ref": item.get("e1rm_ref"),
                "quality": item.get("e1rm_quality"),
                "age_days": item.get("e1rm_age_days"),
            }
        else:
            missing.append(exercise_id)

    if not missing:
        return values, info

    context = context.prior_to(for_date)
    thresholds = prescribe_config.Thresholds.load()
    factors = e1rm_calibration_feature.factors(
        conn, for_date, window_days=thresholds.e1rm_window_days
    )
    for exercise_id in missing:
        calibration = factors.get(exercise_id)
        factor = 1.0 if calibration is None else float(calibration.correction_factor)
        estimate = e1rm_source_feature.select_load_base(
            context.sets,
            exercise_id=exercise_id,
            for_date=for_date,
            window_days=thresholds.e1rm_window_days,
            robust_window_days=thresholds.e1rm_robust_window_days,
            source=thresholds.e1rm_source,
            override=queries.e1rm_override(conn, exercise_id, for_date),
            calibration_factor=factor,
            decay_factor=lambda age: (
                1.0 if context.gap_days is not None and context.gap_days >= 28
                else e1rm_decay_feature.factor(age)
            ),
            history_equivalents=exercises.history_equivalents(exercise_id),
        )
        if estimate is not None:
            values[exercise_id] = estimate.kg
            info[exercise_id] = {
                "kg": round(estimate.kg, 1),
                "source": "reconstructed",
                "ref": estimate.ref,
                "quality": estimate.quality,
                "age_days": estimate.age_days,
            }
        else:
            info[exercise_id] = {"kg": None, "source": "unavailable"}
    return values, info


def _summary_strength(
    conn,
    session_id: str,
    for_date: str,
    sets: pd.DataFrame,
    entities: Mapping[str, Any],
    excluded_set_kinds: Mapping[int, str],
    config,
) -> list[dict[str, Any]]:
    exercises = sorted({str(value) for value in sets["exercise_id"]}) if not sets.empty else []
    rows: list[dict[str, Any]] = []
    for exercise_id in exercises:
        props = dict(entities.get(exercise_id, {}))
        post = strength_observations.session_best(
            sets, session_id, exercise_id, props,
            excluded_set_kinds=excluded_set_kinds,
        )
        observations = strength_observations.session_observations(
            sets, exercise_id, before_date=for_date, cutoff_session_id=session_id,
            excluded_set_kinds=excluded_set_kinds,
        )
        reference = strength_observations.recent_reference(
            observations,
            n=config.recent_observations,
            max_age_days=config.recent_max_age_days,
            as_of=for_date,
        )
        best = strength_observations.best_recent(
            observations, max_age_days=config.recent_max_age_days, as_of=for_date
        )
        personal = strength_observations.personal_best(observations)
        if isinstance(post, strength_observations.RawEstimate):
            personal = strength_observations.personal_best(
                observations + [strength_observations.SessionObservation(
                    exercise_id=exercise_id,
                    session_id=session_id,
                    occurred_on=post.occurred_on,
                    estimate=post,
                )]
            )
        difference = strength_observations.difference_vs_recent(post, reference)
        excluded = []
        for row in sets[sets["exercise_id"].astype(str).eq(exercise_id)].to_dict("records"):
            result = strength_observations.raw_set_e1rm(
                cast(Any, row), props, excluded_set_kinds=excluded_set_kinds
            )
            if isinstance(result, strength_observations.Unavailable):
                excluded.append({"set_id": row.get("set_id"), "reason": result.reason})
            elif result.quality != strength_observations.QUALITY_OK:
                excluded.append({"set_id": row.get("set_id"), "reason": "degraded"})
        rows.append({
            "exercise_id": exercise_id,
            "post": _unavailable_dict(post),
            "recent_reference": _unavailable_dict(reference),
            "best_recent": _unavailable_dict(best),
            "personal_best": _unavailable_dict(personal),
            "difference": difference.as_dict(),
            "excluded": excluded,
        })
    return rows


def _summary_feedback(conn, workout: Mapping[str, Any], session_id: str) -> dict[str, Any]:
    merged = session_feedback_feature.merged(conn, session_id) or {}
    session_row = conn.execute(
        "SELECT session_rpe, duration_min, duration_basis FROM session WHERE session_id = ?",
        (str(session_id),),
    ).fetchone()
    srpe = merged.get("srpe")
    if srpe is None and session_row is not None:
        srpe = session_row["session_rpe"]
    if srpe is None:
        srpe = workout.get("session_rpe")
    duration = merged.get("duration_min")
    if duration is None and session_row is not None:
        duration = session_row["duration_min"]
    if duration is None:
        duration = workout.get("duration_min")
    duration_source = workout.get("duration_source") or (
        None if session_row is None else session_row["duration_basis"]
    )
    load = monitoring.session_load({"srpe": srpe, "duration_min": duration})
    return {
        "srpe": None if srpe is None else float(srpe),
        "duration_min": None if duration is None else float(duration),
        "duration_source": duration_source,
        "session_load_au": None if isinstance(load, monitoring.Unavailable) else float(load),
        "session_load_status": load.as_dict() if isinstance(load, monitoring.Unavailable) else "observed",
        "productivity": merged.get("productivity"),
        "sources": merged.get("sources", {}),
    }


def _summary_power_velocity(
    sets: pd.DataFrame,
    exercises: list[str],
) -> list[dict[str, Any]]:
    """Expose the existing same-load mean-velocity helper for power exercise/load pairs."""
    rows: list[dict[str, Any]] = []
    for exercise_id in exercises:
        work = sets[sets["exercise_id"].astype(str).eq(exercise_id)] if not sets.empty else sets
        loads = sorted({
            float(value)
            for value in pd.to_numeric(work["load_kg"], errors="coerce").dropna()
            if float(value) > 0
        }) if not work.empty else []
        for load_kg in loads:
            result = monitoring.mean_velocity_change(sets, exercise_id, load_kg)
            if isinstance(result, monitoring.VelocityChange):
                rows.append(result.as_dict())
            else:
                rows.append({
                    "exercise_id": exercise_id,
                    "load_kg": load_kg,
                    "status": result.status,
                    "reason": result.reason,
                })
    return rows


def _summary_quality_stop(conn, workout_id: str) -> dict[str, Any]:
    """A quality stop is recorded only if an explicit event exists; never inferred."""
    rows = [
        dict(row)
        for row in conn.execute(
            "SELECT event_type, payload_json FROM workout_event "
            "WHERE workout_id = ? AND event_type = 'quality_stop' ORDER BY event_id",
            (str(workout_id),),
        )
    ]
    if not rows:
        return {"status": "not_recorded"}
    return {
        "status": "recorded",
        "events": [
            {"event_type": row["event_type"], "payload": json.loads(row["payload_json"] or "{}")}
            for row in rows
        ],
    }


def _summary_special(
    conn,
    workout: Mapping[str, Any],
    session_id: str,
    sets: pd.DataFrame,
    entities: Mapping[str, Any],
    config,
    linked_exposures: list[dict[str, Any]],
    *,
    context: RuleContext,
) -> dict[str, Any]:
    for_date = str(workout["for_date"])
    rule = load_document().rule("PRG-SPINE-001")
    costs = registry.weekly_spinal_costs(rule, context)
    week = registry.iso_week(for_date)
    weekly = costs.get(week, {"cost": 0.0, "exercises": {}})
    heavy = heavy_spinal.compute(context.sets, on_date=for_date)
    demand_catalogue = demands_feature.load()
    power = monitoring.power_exposure(sets, entities, config)
    power["mean_velocity_change"] = _summary_power_velocity(sets, power.get("exercises", []))
    return {
        "power": power,
        "quality_stop": _summary_quality_stop(conn, session_id),
        "high_intensity": [
            {
                "exposure_id": row.get("exposure_id"),
                "kind": row.get("kind"),
                "exercise_id": row.get("exercise_id"),
                "set_id": row.get("set_id"),
                "test_type": row.get("test_type"),
                "performed_on": row.get("performed_on"),
            }
            for row in linked_exposures
        ],
        "spinal": {
            **monitoring.spinal_summary({week: weekly}, session_id),
            "week": week,
            "weekly_cost": float(weekly.get("cost", 0.0)),
            "weekly_cap": float(rule.params.get("cap", 0)),
            "heavy_sets": heavy,
            "axial_demand": monitoring.axial_demand_counts(sets, demand_catalogue),
            "label": "ordinal exposure, not lumbar load",
        },
    }


def _summary_evidence(
    *,
    for_date: str,
    adherence_payload: Mapping[str, Any],
    vbt_payload: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Evidence items for the numbers this page shows.

    Values are copied from payloads the owning services already produced; nothing is
    recalculated here. Gates describe whether the evidence is readable, never whether the
    session was good.
    """
    items: list[dict[str, Any]] = []
    if adherence_payload.get("status") == "available":
        view = adherence_payload.get("final_plan") or {}
        matched_rows = [
            row
            for exercise in view.get("exercises") or []
            for row in exercise.get("sets") or []
            if row.get("matched") is True and row.get("set_id") is not None
        ]
        set_ids = [row.get("set_id") for row in matched_rows]
        slots = view.get("set_completion") or {}
        denominator = int(slots.get("denominator") or 0)
        items.append(
            EvidenceItem(
                source="adherence.set_completion",
                source_ids=tuple(set_ids),
                window_start=for_date,
                window_end=for_date,
                value={
                    "numerator": slots.get("numerator"),
                    "denominator": slots.get("denominator"),
                    "ratio": slots.get("ratio"),
                },
                source_fingerprint=make_source_fingerprint(matched_rows),
                n=denominator,
                gate="signal" if denominator else "insufficient",
                comparability="comparable" if denominator else "not_comparable",
                quality_flags=tuple(
                    str(code)
                    for code in (adherence_payload.get("quality") or {}).get(
                        "unavailable_metrics"
                    )
                    or ()
                ),
                limitations=(
                    "prescription adherence is descriptive; it is not a training outcome",
                ),
                rule_ids=("DEC-AFC-01",),
            ).as_dict()
        )
    if vbt_payload.get("status") == "available":
        quality = vbt_payload.get("quality") or {}
        comparable_rows = [
            row
            for row in vbt_payload.get("sets") or []
            if row.get("comparable") is True and row.get("set_id") is not None
        ]
        comparable_ids = [row.get("set_id") for row in comparable_rows]
        comparable_sets = int(quality.get("comparable_sets") or 0)
        gate = (
            "signal"
            if comparable_sets >= residual.MIN_OBSERVATIONS
            else "insufficient"
        )
        items.append(
            EvidenceItem(
                source="vbt.target_comparison",
                source_ids=tuple(comparable_ids),
                window_start=for_date,
                window_end=for_date,
                value={
                    "target_sets": quality.get("target_sets"),
                    "comparable_sets": quality.get("comparable_sets"),
                    "excluded_sets": quality.get("excluded_sets"),
                },
                source_fingerprint=make_source_fingerprint(comparable_rows),
                n=comparable_sets,
                gate=gate,
                comparability="comparable" if comparable_sets else "not_comparable",
                quality_flags=tuple(
                    str(code) for code in (quality.get("reasons") or {})
                ),
                limitations=(
                    "targets are evaluated at the prescribed load, reps and RIR; the median fallback is "
                    "flat; not a success score",
                ),
            ).as_dict()
        )
    return items


def _summary_quality_flags(
    adherence_payload: Mapping[str, Any],
    vbt_payload: Mapping[str, Any],
    feedback: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Collect the limitations that qualify a number on this page.

    A flag means "read the number with this in mind", never "the session failed". Codes reuse
    the vocabulary the owning service already emits; nothing new is inferred here.
    """
    flags: list[dict[str, Any]] = []
    seen: set[str] = set()

    def add(code: str, detail: Any = None) -> None:
        if code in seen:
            return
        seen.add(code)
        flags.append({"code": str(code), "detail": None if detail is None else str(detail)})

    if adherence_payload.get("status") != "available":
        add("adherence_unavailable", adherence_payload.get("reason"))
    else:
        quality = adherence_payload.get("quality") or {}
        if quality.get("plan_modified"):
            add("plan_modified", "plan edited during the workout")
        if quality.get("legacy_plan_without_order_index"):
            add("legacy_plan_without_order_index")
        if quality.get("sets_without_rir"):
            add("sets_without_rir", quality.get("sets_without_rir"))
        unmatched = quality.get("unmatched_sets") or {}
        if unmatched.get("final_plan"):
            add("unmatched_sets", unmatched.get("final_plan"))
        ambiguous = quality.get("ambiguous_attribution") or {}
        if ambiguous.get("final_plan"):
            add("ambiguous_attribution", ambiguous.get("final_plan"))
        for code in quality.get("unavailable_metrics") or ():
            add(code)

    if vbt_payload.get("status") != "available":
        add("vbt_unavailable", vbt_payload.get("reason"))
    else:
        vbt_quality = vbt_payload.get("quality") or {}
        if vbt_quality.get("target_sets") and not vbt_quality.get("comparable_sets"):
            add("vbt_no_comparable_sets")
        if (vbt_quality.get("target_metadata") or {}).get("legacy"):
            add("vbt_legacy_target")

    if feedback.get("srpe") is None:
        add("srpe_not_recorded")
    return flags


def _summary_observation(
    adherence_payload: Mapping[str, Any],
    vbt_payload: Mapping[str, Any],
    for_date: str,
) -> dict[str, Any] | None:
    """One deterministic per-workout observation, or None when nothing qualifies.

    Descriptive only: it cites the evidence that produced it, abstains silently when the data
    cannot support a claim, and never changes a prescription (DEC-AFC-08). The families are the
    same definitions the reports already use; this function selects, it does not calculate.
    """
    candidates: list[tuple[float, int, str, str, EvidenceItem]] = []
    if adherence_payload.get("status") == "available":
        final = adherence_payload.get("final_plan") or {}
        details = [
            detail
            for exercise in final.get("exercises") or []
            for detail in exercise.get("sets") or []
            if detail.get("set_id") is not None
        ]
        matched_rows = [detail for detail in details if detail.get("matched") is True]
        set_ids = tuple(detail["set_id"] for detail in matched_rows)
        rir = final.get("rir") or {}
        rir_ids = tuple(rir.get("evaluated_set_ids") or ())
        rir_id_set = set(rir_ids)
        rir_rows = [detail for detail in details if detail.get("set_id") in rir_id_set]
        evaluated = int(rir.get("evaluated_sets") or 0)
        deviation = rir.get("mean_deviation")
        tolerance = float(rir.get("tolerance") or 1)
        if evaluated and deviation is not None and abs(float(deviation)) > tolerance:
            direction = "above" if float(deviation) > 0 else "below"
            candidates.append((
                abs(float(deviation)) / tolerance, 0, "rir",
                f"RIR averaged {float(deviation):+.1f} from target across "
                f"{evaluated} rated working set(s).",
                EvidenceItem(
                    source="adherence.rir",
                    source_ids=rir_ids,
                    window_start=for_date,
                    window_end=for_date,
                    value={
                        "mean_deviation": deviation,
                        "tolerance": tolerance,
                        "direction": direction,
                        "evaluated_sets": evaluated,
                    },
                    source_fingerprint=make_source_fingerprint(rir_rows),
                    unit="rir",
                    n=evaluated,
                    gate="signal",
                    quality_flags=(
                        ("sets_without_rir",)
                        if int(rir.get("unavailable_sets") or 0) > 0 else ()
                    ),
                    limitations=(
                        "RIR is self-reported; this is descriptive, not a judgment of effort",
                    ),
                    rule_ids=("PRG-RIR-001", "DEC-AFC-01"),
                ),
            ))
        slots = final.get("set_completion") or {}
        denominator = int(slots.get("denominator") or 0)
        missing = denominator - int(slots.get("numerator") or 0)
        if denominator and missing > 0:
            candidates.append((
                missing / denominator, 1, "incomplete_work",
                f"{missing} of {denominator} prescribed working slot(s) were not filled.",
                EvidenceItem(
                    source="adherence.set_completion",
                    source_ids=set_ids,
                    window_start=for_date,
                    window_end=for_date,
                    value={
                        "missing_sets": missing,
                        "denominator": denominator,
                        "set_completion": slots.get("ratio"),
                    },
                    source_fingerprint=make_source_fingerprint(matched_rows),
                    unit="sets",
                    n=denominator,
                    gate="signal",
                    limitations=(
                        "unperformed prescribed slots are descriptive; this is not athlete failure",
                    ),
                    rule_ids=("DEC-AFC-01",),
                ),
            ))
    if vbt_payload.get("status") == "available":
        within = outside = 0
        for exercise in vbt_payload.get("exercises") or []:
            ratio = exercise.get("within_calibration_band") or {}
            within += int(ratio.get("numerator") or 0)
            outside += int(ratio.get("denominator") or 0) - int(ratio.get("numerator") or 0)
        comparable = within + outside
        if comparable and outside / comparable >= 0.5:
            comparable_rows = [
                row
                for row in vbt_payload.get("sets") or []
                if row.get("comparable") is True and row.get("set_id") is not None
            ]
            set_ids = tuple(row.get("set_id") for row in comparable_rows)
            candidates.append((
                outside / comparable, 2, "vbt",
                f"{outside} of {comparable} comparable velocity set(s) fell outside the "
                f"calibration band.",
                EvidenceItem(
                    source="vbt_analysis.band",
                    source_ids=set_ids,
                    window_start=for_date,
                    window_end=for_date,
                    value={
                        "sets_outside_band": outside,
                        "comparable_sets": comparable,
                    },
                    source_fingerprint=make_source_fingerprint(comparable_rows),
                    unit="sets",
                    n=comparable,
                    gate="signal",
                    limitations=(
                        "a residual outside the calibration band is not a failed session",
                    ),
                    rule_ids=("DEC-AFC-01",),
                ),
            ))
    if not candidates:
        return None
    severity, _, family, text, item = max(candidates, key=lambda row: (row[0], -row[1]))
    evidence = item.as_dict()
    return {
        "family": family,
        "text": text,
        "gate": evidence["gate"],
        "n": evidence["n"],
        "evidence_id": evidence["evidence_id"],
        "evidence": evidence,
        "limitations": evidence["limitations"],
        "basis": "deterministic selection over the session's own evidence",
    }


def summary(
    conn, workout_id: str, *, include_ratios: bool = True
) -> dict[str, Any]:
    """Read-only descriptive summary for a completed workout.

    Includes the Phase 3 target-versus-actual comparison alongside the existing descriptive
    sections. No historical comparability, ratios or longitudinal trend is computed here. Raw
    performance is formula-derived; load-base provenance is used only for relative intensity.

    Relative-strength ratios are the expensive part: each one walks the whole lift history, and
    the native report does not render them. `include_ratios=False` returns an empty list instead
    of a slow request. The clean-set snapshot shares one read of the same window across the
    sections that ask for it.
    """
    with queries.clean_sets_snapshot(conn):
        return _summary_payload(conn, workout_id, include_ratios=include_ratios)


def _summary_payload(
    conn, workout_id: str, *, include_ratios: bool
) -> dict[str, Any]:
    """Build the read-only summary of a completed workout.

    Everything is derived from the clean-set frame and the session row; nothing is written.
    A missing metric stays None (or unavailable) rather than becoming zero, and ratios are
    only included when the caller asked for them.
    """
    data = get(conn, workout_id)
    if data is None:
        raise ValueError("workout not found")
    if data.get("status") != "completed":
        raise WorkoutNotCompleted("workout must be completed before a summary is available")
    session_id = str(data["workout_id"])
    for_date = str(data["for_date"])
    # The summary reads the same clean-set frame as every other consumer; it never re-reads
    # the raw import or recomputes a set from the plan.
    frame = queries.clean_sets(conn, start=for_date, end=for_date)
    if not frame.empty:
        frame = frame[frame["session_id"].astype(str).eq(session_id)].copy()
    entities = exercises.taxonomy().entities
    config = monitoring.MonitoringConfig.load()
    excluded_set_kinds, linked_exposures = _summary_session_exposures(conn, session_id)
    ordinary = _summary_ordinary_sets(
        frame, excluded_set_kinds=excluded_set_kinds, entities=entities, config=config
    )
    # One rule context serves both the load-base fallback and the spinal summary.
    context = RuleContext.from_store(conn, end=for_date)
    load_values, load_info = _summary_load_bases(
        conn, data, frame, entities, for_date=for_date, context=context
    )
    relative = monitoring.relative_intensity_distribution(
        frame,
        load_values,
        config,
        taxonomy=entities,
        excluded_set_kinds=excluded_set_kinds,
    )
    actual_ids = sorted({str(value) for value in frame["exercise_id"]}) if not frame.empty else []
    # Each exercise is summarised from its own rows; missing measurements remain unavailable.
    per_exercise = []
    for exercise_id in actual_ids:
        exercise_sets = frame[frame["exercise_id"].astype(str).eq(exercise_id)]
        per_exercise.append({
            "exercise_id": exercise_id,
            "sets": int(len(exercise_sets[exercise_sets["is_working_set"].fillna(False).astype(bool)])),
            "reps": _summary_value(monitoring.completed_reps(exercise_sets, session_id)),
            "tonnage_kg": _summary_value(monitoring.exercise_tonnage(exercise_sets, exercise_id)),
            "hard_sets": monitoring.hard_sets(exercise_sets),
            "near_failure_sets": monitoring.near_failure_sets(exercise_sets),
            "load_base": load_info.get(exercise_id, {"kg": None, "source": "unavailable"}),
        })
    # Adherence reads the materialised leaf rows, not the live workout_set draft, so a later
    # history correction is reflected in the completed summary. A voided session is excluded
    # from metrics, so its adherence is explicitly unavailable rather than silently recomputed.
    session_row = conn.execute(
        "SELECT voided FROM session WHERE session_id = ?", (session_id,)
    ).fetchone()
    if session_row is not None and int(session_row["voided"] or 0):
        adherence_payload = adherence.unavailable("session_voided")
        vbt_payload = vbt_analysis.unavailable("session_voided")
    else:
        adherence_payload = adherence.analyse({
            **data,
            "sets": queries.session_clean_sets(conn, session_id),
            "execution": execution_view(conn, session_id),
        })
        vbt_payload = data.get("vbt") or vbt_analysis.unavailable("vbt_unavailable")
    feedback = _summary_feedback(conn, data, session_id)
    strength = _summary_strength(
        conn, session_id, for_date, frame, entities, excluded_set_kinds, config
    )
    special = _summary_special(
        conn, data, session_id, frame, entities, config, linked_exposures,
        context=context,
    )
    comparison = comparisons_feature.comparable_sessions(
        conn,
        session_id,
        window_days=config.comparability_window_weeks * 7,
        min_overlap=config.comparability_min_overlap,
        min_prior_sessions=config.comparability_min_prior_sessions,
    )
    ratios: list[Any] = []
    if include_ratios:
        selected_ids = set(actual_ids)
        for relationship in relative_strength_feature.load_relationships():
            if (
                relationship.numerator in selected_ids
                or relationship.denominator in selected_ids
            ):
                ratios.append(
                    relative_strength_feature.current_ratio(conn, relationship, for_date)
                )
            if len(ratios) >= 2:
                break
    working = frame[frame["is_working_set"].fillna(False).astype(bool)] if not frame.empty else frame
    rir_coverage = (
        float(working["rir"].notna().mean()) if not working.empty else None
    )
    raw_ok = sum(
        1 for item in strength
        if item.get("post", {}).get("status") == strength_observations.STATUS_ESTIMATED
    )
    payload = {
        "workout_id": data["workout_id"],
        "session_id": session_id,
        "for_date": for_date,
        "session_type": data.get("session_type"),
        "status": data.get("status"),
        # Whether a device's events are still expected (D8). `none` means nothing is pending;
        # `open` means the totals below may still grow; `closed` means late arrivals are
        # preserved but excluded.
        "reconciliation": reconciliation.state(conn, str(data["workout_id"])),
        "strength": strength,
        "dose": {
            "per_exercise": per_exercise,
            "relative_intensity": relative,
            "rir": monitoring.rir_distribution(ordinary),
            "patterns": monitoring.pattern_distribution(ordinary, entities),
        },
        "special": special,
        "feedback": feedback,
        "ratios": [
            value.as_dict() if hasattr(value, "as_dict") else value
            for value in ratios
        ],
        "comparison": comparison,
        "adherence": adherence_payload,
        "vbt": vbt_payload,
        "observation": _summary_observation(
            adherence_payload, vbt_payload, for_date
        ),
        "evidence": _summary_evidence(
            for_date=for_date,
            adherence_payload=adherence_payload,
            vbt_payload=vbt_payload,
        ),
        "quality": {
            "flags": _summary_quality_flags(adherence_payload, vbt_payload, feedback),
            "coverage": {
                "rir": rir_coverage,
                "e1rm": None if not strength else raw_ok / len(strength),
            },
        },
        "basis": {
            "performance": "raw_formula_epley_rir",
            "decay": "not_applied",
            "calibration": "not_applied",
        },
    }
    return payload


def _minimum_session_summary(workout: Mapping[str, Any]) -> dict[str, Any] | None:
    """Target, planning estimate and measured length side by side.

    The estimate is a planning aid, not a measurement (LIM-47), so the ended screen shows all
    three numbers rather than letting the estimate stand in for the clock. The estimate is
    recomputed from the plan as it stands, because in-session edits change the work.
    """
    notes = (workout.get("plan") or {}).get("notes") or {}
    if not notes:
        notes = (workout.get("original_plan") or {}).get("notes") or {}
    note = notes.get("minimum_session") or {}
    if not note.get("requested"):
        return None
    measured = workout.get("duration_min")
    return {
        "requested": True,
        "target_minutes": note.get("target_minutes"),
        "estimated_minutes": minimum_session_mod.estimate_minutes(
            (workout.get("plan") or {}).get("items") or ()
        ),
        "measured_minutes": None if measured is None else round(float(measured), 1),
        "duration_source": workout.get("duration_source"),
        "status": note.get("status"),
    }


def _form_ratings(conn, workout_id: str) -> list[dict]:
    """Latest optional post-lift rating per exercise, in first-rated order."""
    rows = conn.execute(
        "SELECT form_id, exercise_id, rating, note FROM workout_form_rating "
        "WHERE workout_id = ? ORDER BY form_id",
        (str(workout_id),),
    ).fetchall()
    out: dict[str, dict] = {}
    for row in rows:
        out[str(row["exercise_id"])] = {
            "form_id": int(row["form_id"]),
            "exercise_id": str(row["exercise_id"]),
            "rating": int(row["rating"]),
            "note": row["note"],
        }
    return list(out.values())


def set_form_rating(conn, workout_id: str, *, exercise_id: str, rating: int,
                    note: str | None = None, late: bool = False,
                    allow_unplanned: bool = False,
                    operation_id: str | None = None) -> dict:
    """Record/amend one optional 1-5 post-lift form rating while the workout is open.

    A rating captured on the watch while it was disconnected may arrive after the phone
    finished; inside the reconciliation window it is appended to both the draft and the durable
    `session_form_rating` so reports see it too (WP2a). `allow_unplanned` is the manual
    recovery path: its plan snapshot is empty by design, so a rating for a performed (or
    even zero-set) exercise must not be refused for not being in a plan that was never
    started; taxonomy validation still applies.
    """
    with db.transaction(conn):
        workout = get(conn, workout_id)
        if workout is None:
            raise ValueError("workout not found")
        late_applied = _late_window(conn, workout, late, {
            "exercise_id": exercise_id, "rating": rating, "note": note,
        })
        exercise_id = _validate_exercise(exercise_id)
        value = int(rating)
        if not 1 <= value <= 5:
            raise ValueError("form rating must be between 1 and 5")
        plan_ids = {str(item.get("exercise_id")) for item in (workout.get("plan") or {}).get("items") or []}
        set_ids = {str(item.get("exercise_id")) for item in _sets(conn, workout_id)}
        if not allow_unplanned and exercise_id not in plan_ids and exercise_id not in set_ids:
            raise ValueError(f"{exercise_id} is not part of this workout")
        conn.execute(
            "INSERT INTO workout_form_rating (workout_id, exercise_id, rating, note) "
            "VALUES (?, ?, ?, ?)",
            (str(workout_id), exercise_id, value, note or None),
        )
        form_payload: dict[str, Any] = {
            "exercise_id": exercise_id, "rating": value, "late": late_applied,
        }
        if operation_id:
            form_payload["operation_id"] = operation_id
        _event(conn, workout_id, "form_rating", form_payload)
        if late_applied:
            conn.execute(
                "INSERT INTO session_form_rating (session_id, exercise_id, rating, note) "
                "VALUES (?, ?, ?, ?)",
                (str(workout_id), exercise_id, value, note or None),
            )
        _touch(conn, workout_id)
        return _get_required(conn, workout_id)


def _sets(conn, workout_id: str) -> list[dict]:
    """Replay append-only set events so an import can correct a set without mutating it."""
    rows = conn.execute(
        "SELECT * FROM workout_set WHERE workout_id = ? ORDER BY set_id", (workout_id,)
    ).fetchall()
    state = {int(row["set_id"]): dict(row) for row in rows}
    removed: set[int] = set()
    events = conn.execute(
        "SELECT event_type, target_set_id, payload_json FROM workout_event "
        "WHERE workout_id = ? ORDER BY event_id",
        (workout_id,),
    ).fetchall()
    for event in events:
        target = event["target_set_id"]
        if target is None or int(target) not in state:
            continue
        if event["event_type"] == "remove_set":
            removed.add(int(target))
        elif event["event_type"] == "restore_set":
            removed.discard(int(target))
        elif event["event_type"] == "update_set":
            payload = json.loads(event["payload_json"] or "{}")
            state[int(target)].update({
                key: payload[key]
                for key in ("exercise_id", "load_kg", "reps", "rir", "velocity", "source", "set_role")
                if key in payload
            })
    return [row for key, row in sorted(state.items()) if key not in removed]


def _current_reps(conn, workout_id: str) -> dict[int, dict]:
    """Return the latest per-rep snapshot for each set; empty means no detail."""
    rows = conn.execute(
        "SELECT * FROM workout_rep_event WHERE workout_id = ? ORDER BY event_id",
        (workout_id,),
    ).fetchall()
    state: dict[int, dict] = {}
    for row in rows:
        try:
            reps = json.loads(row["reps_json"] or "[]")
        except (TypeError, ValueError):
            reps = []
        state[int(row["set_id"])] = {
            "reps": reps,
            "source": row["source"],
            "batch_id": row["batch_id"],
        }
    return state


def _append_reps(conn, workout_id: str, set_id: int, reps: list[dict], *,
                 source: str, batch_id: str | None = None) -> dict | None:
    """Append a rep snapshot and return the prior one, for undo."""
    prior = _current_reps(conn, workout_id).get(int(set_id))
    clean = [
        {"rep_index": int(item["rep_index"]),
         "velocity_mps": float(item["velocity_mps"])}
        for item in sorted(reps, key=lambda item: int(item["rep_index"]))
    ]
    conn.execute(
        "INSERT INTO workout_rep_event (workout_id, set_id, reps_json, source, batch_id) "
        "VALUES (?, ?, ?, ?, ?)",
        (workout_id, int(set_id), json.dumps(clean, separators=(",", ":")), source, batch_id),
    )
    return prior


def _rep_summary(reps: list[dict]) -> dict | None:
    if not reps:
        return None
    ordered = sorted(reps, key=lambda item: int(item["rep_index"]))
    first = float(ordered[0]["velocity_mps"])
    last = float(ordered[-1]["velocity_mps"])
    values = [float(item["velocity_mps"]) for item in ordered]
    return {
        "count": len(ordered),
        "first": round(first, 3),
        "last": round(last, 3),
        "mean": round(sum(values) / len(values), 3),
        "min": round(min(values), 3),
        "max": round(max(values), 3),
        "loss_abs": round(first - last, 3),
        "loss_pct": round((first - last) / first * 100, 2) if first else None,
    }


def _elapsed(data: Mapping[str, Any]) -> int:
    start = _parse(data.get("started_at"))
    if start is None:
        return 0
    end = _parse(data.get("ended_at")) or dt.datetime.now(dt.UTC)
    return max(0, int((end - start).total_seconds()))


def _touch(conn, workout_id: str) -> None:
    """Record user activity for the idle warning and abandonment sweep."""
    conn.execute(
        "UPDATE workout_session SET last_activity_at = ? WHERE workout_id = ?",
        (_now(), workout_id),
    )


def _event(conn, workout_id: str, event_type: str, payload: dict,
           target_set_id: int | None = None) -> None:
    conn.execute(
        "INSERT INTO workout_event (workout_id, event_type, target_set_id, payload_json) "
        "VALUES (?, ?, ?, ?)",
        (workout_id, event_type, target_set_id,
         json.dumps(payload, separators=(",", ":"), allow_nan=False)),
    )


def _positive_int(value, label: str) -> int:
    """Accept an integer value without silently truncating a fractional one."""
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a positive integer")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{label} must be a positive integer")
        parsed = int(value)
    elif isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
    else:
        raise ValueError(f"{label} must be a positive integer")
    if parsed < 1:
        raise ValueError(f"{label} must be a positive integer")
    return parsed


def _rep_velocity_detail(reps: int | None, values) -> list[dict]:
    """Validate optional per-rep velocities before a set is written."""
    if not values:
        return []
    if not isinstance(values, list):
        raise ValueError("rep_velocities must be a list")
    if reps is None:
        raise ValueError("reps are required with per-rep velocities")
    rep_count = _positive_int(reps, "reps")
    ordered: dict[int, float] = {}
    for position, item in enumerate(values, start=1):
        if isinstance(item, dict):
            rep_index = _positive_int(
                item.get("rep_index", position), "per-rep index"
            )
            raw_velocity = item.get("velocity_mps")
        else:
            rep_index = position
            raw_velocity = item
        if isinstance(raw_velocity, bool) or raw_velocity is None:
            raise ValueError("per-rep velocity must be finite and positive")
        try:
            velocity = float(raw_velocity)
        except (TypeError, ValueError) as exc:
            raise ValueError("per-rep velocity must be finite and positive") from exc
        if not math.isfinite(velocity) or velocity <= 0:
            raise ValueError("per-rep velocity must be finite and positive")
        if rep_index > rep_count:
            raise ValueError(
                f"per-rep index {rep_index} exceeds reps {rep_count}"
            )
        if rep_index in ordered:
            raise ValueError(f"duplicate per-rep index {rep_index}")
        ordered[rep_index] = velocity
    return [
        {"rep_index": index, "velocity_mps": round(velocity, 3)}
        for index, velocity in sorted(ordered.items())
    ]


def _plan_item_index(workout: Mapping[str, Any], exercise_id: str,
                     plan_item_index: int | None) -> int | None:
    """Resolve an actual set to a frozen plan item without guessing from its name.

    An explicit index is authoritative and must point at the same exercise. Without one,
    resolve only when the exercise appears exactly once; a repeated exercise is ambiguous
    and must remain unmatched rather than being assigned to the first occurrence.
    """
    items = list((workout.get("plan") or {}).get("items") or [])
    if plan_item_index is not None:
        identity = int(plan_item_index)
        # New clients send the stable identity. Old clients send the display position; accept
        # that only when it names the same exercise, so a shifted index is never misattributed.
        for position, item in enumerate(items):
            if (_item_identity(item, position) == identity
                    and str(item.get("exercise_id")) == exercise_id):
                return identity
        if 0 <= identity < len(items):
            item = items[identity]
            if str(item.get("exercise_id")) == exercise_id:
                return _item_identity(item, identity)
        raise ValueError("plan_item_index does not match exercise_id")
    matches = [
        position for position, item in enumerate(items)
        if str(item.get("exercise_id")) == exercise_id
    ]
    if len(matches) != 1:
        return None
    return _item_identity(items[matches[0]], matches[0])


def _substitution_attribution(
    workout: Mapping[str, Any],
    exercise_id: str,
    substitutes_plan_item_index: int,
    plan_item_index: int | None,
) -> tuple[int, int]:
    """Resolve the frozen plan slot an annotated substitution replaced.

    The annotation is new-client input, so it is validated strictly: it must name a plan
    item, the performed exercise must differ from the planned one, and an explicit
    `plan_item_index` must agree. Both stored columns carry the same slot — the attribution
    and the record that the set replaced it (DEC-RESOLVER-23).
    """
    if isinstance(substitutes_plan_item_index, bool) or not isinstance(
        substitutes_plan_item_index, int
    ):
        raise ValueError("substitutes_plan_item_index must be an integer")
    for position, item in enumerate((workout.get("plan") or {}).get("items") or []):
        identity = _item_identity(item, position)
        if identity != substitutes_plan_item_index:
            continue
        if str(item.get("exercise_id")) == str(exercise_id):
            raise ValueError(
                "substitutes_plan_item_index must name a different exercise "
                "from the performed one"
            )
        if plan_item_index is not None and int(plan_item_index) != identity:
            raise ValueError(
                "plan_item_index must equal substitutes_plan_item_index for a substitution"
            )
        return identity, identity
    raise ValueError("substitutes_plan_item_index does not name a plan item")


def _set_attribution(
    workout: Mapping[str, Any],
    exercise_id: str,
    plan_item_index: int | None,
    substitutes_plan_item_index: int | None,
) -> tuple[int | None, int | None]:
    """Resolve a performed set's plan attribution without ever guessing.

    An annotated substitution is authoritative. Otherwise an explicit index that does not
    name the performed exercise is dropped: the set is preserved as extra work instead of
    being attributed to the item the frozen plan now holds. The frozen plan never changes, so
    this only covers a stale or buggy client index and a legacy replay.
    """
    if substitutes_plan_item_index is not None:
        return _substitution_attribution(
            workout, exercise_id, substitutes_plan_item_index, plan_item_index
        )
    try:
        return _plan_item_index(workout, exercise_id, plan_item_index), None
    except ValueError:
        return None, None


def plan_attribution_dropped(
    conn,
    workout_id: str,
    *,
    exercise_id: str,
    plan_item_index: int | None,
    substitutes_plan_item_index: int | None = None,
) -> bool:
    """Whether an explicit plan item index would be stored as extra work instead.

    The set is still preserved; this is the server-side signal that its plan attribution was
    dropped because the frozen plan no longer names that exercise at the requested index.
    An absent index (auto-attribution) or an annotated substitution is never a drop.
    """
    if plan_item_index is None or substitutes_plan_item_index is not None:
        return False
    workout = get(conn, workout_id)
    if workout is None:
        return False
    try:
        _plan_item_index(workout, exercise_id, plan_item_index)
    except ValueError:
        return True
    return False


def _same_number(left, right) -> bool:
    """Compare two optional REAL columns without treating 100 and 100.0 as different."""
    if left is None or right is None:
        return left is None and right is None
    try:
        return abs(float(left) - float(right)) < 1e-9
    except (TypeError, ValueError):
        return False


def _same_int(left, right) -> bool:
    """Compare two optional INTEGER columns, never coercing a fractional value."""
    if left is None or right is None:
        return left is None and right is None
    try:
        return int(left) == int(right)
    except (TypeError, ValueError):
        return False


def _performed_stamp(value: dt.datetime | None) -> str | None:
    """Canonical performed timestamp: UTC, milliseconds, timezone representation irrelevant.

    Storage truncates to milliseconds, so canonicalising the same way keeps a retry of an
    equivalent ISO-8601 value (a Z suffix, another offset, or leftover microseconds) a true
    replay instead of a false conflict, while still separating distinct instants.
    """
    if value is None:
        return None
    utc = value.astimezone(dt.UTC)
    return utc.replace(
        microsecond=(utc.microsecond // 1000) * 1000
    ).isoformat(timespec="milliseconds")


def _rep_detail_matches(
    stored: list[dict] | None,
    wanted: list[dict],
) -> bool:
    """Compare the per-rep velocity snapshot as canonical (index, rounded value) pairs."""
    stored = list(stored or [])
    if len(stored) != len(wanted):
        return False
    for left, right in zip(stored, wanted, strict=True):
        if not _same_int(left.get("rep_index"), right.get("rep_index")):
            return False
        if not _same_number(left.get("velocity_mps"), right.get("velocity_mps")):
            return False
    return True


def _set_payload_matches(
    conn,
    existing: Mapping[str, Any],
    *,
    workout_id: str,
    exercise_id: str,
    set_index: int,
    load_kg: float | None,
    reps,
    rir,
    velocity: float | None,
    rep_detail: list[dict],
    source: str,
    item_index: int | None,
    substitutes_index: int | None,
    performed: dt.datetime | None,
    origin_device_id: str | None = None,
) -> bool:
    """Is this request the same immutable set the stored row already holds?

    Every field the client can send is compared, so a different set is never mistaken for a
    replay. Server-assigned values (set_id, event ids) are excluded; created_at is compared
    only when the client supplied performed_at, because otherwise it is the server's own
    arrival time and a retry necessarily produces a different one.
    """
    if str(existing["exercise_id"]) != str(exercise_id):
        return False
    if not _same_int(existing["set_index"], set_index):
        return False
    if not _same_number(existing["load_kg"], load_kg):
        return False
    if not _same_int(existing["reps"], reps) or not _same_int(existing["rir"], rir):
        return False
    if not _same_number(existing["velocity"], velocity):
        return False
    if str(existing["source"] or "") != str(source):
        return False
    if not _same_int(existing["prescription_item_index"], item_index):
        return False
    if not _same_int(existing["substitutes_plan_item_index"], substitutes_index):
        return False
    try:
        stored_origin = existing["origin_device_id"]
    except (IndexError, KeyError):
        stored_origin = None
    if stored_origin != origin_device_id:
        return False
    if performed is not None:
        stored_stamp = _performed_stamp(_parse(existing["created_at"]))
        if stored_stamp != _performed_stamp(performed):
            return False
    stored_reps = _current_reps(conn, workout_id).get(int(existing["set_id"]))
    return _rep_detail_matches(
        (stored_reps or {}).get("reps"), rep_detail
    )


def add_set(
    conn,
    workout_id: str,
    *,
    exercise_id: str,
    load_kg: float | None = None,
    reps: int | None = None,
    rir: int | None = None,
    velocity: float | None = None,
    source: str = "manual",
    set_index: int | None = None,
    plan_item_index: int | None = None,
    substitutes_plan_item_index: int | None = None,
    rep_velocities: list[dict] | None = None,
    performed_at: str | None = None,
    late: bool = False,
    origin_device_id: str | None = None,
    operation_id: str | None = None,
    performed_future_tolerance_minutes: float = 1,
) -> dict:
    """Append one performed set; an exact retry is idempotent, a different one is rejected.

    The whole read-validate-allocate-insert sequence runs inside the write transaction, so an
    automatic set index cannot be allocated from a snapshot another writer has already moved
    past, and a concurrent execution change is serialised with the attribution decision
    (DEC-RESOLVER-23). A retry after a lost response is recognised from the complete immutable
    payload, never from a matching index alone. When the client supplies its idempotency
    operation id, it is recorded on the set event so a replay after the finite receipt
    retention can still reuse the originally assigned index instead of duplicating the set.
    """
    with db.transaction(conn):
        workout = get(conn, workout_id)
        if workout is None:
            raise ValueError("workout not found")
        # A completed session still accepts events from a device that was unreachable when it
        # finished, for a bounded window (D8); after it the arrival is preserved, never deleted.
        late_applied = _late_window(conn, workout, late, {
                        "exercise_id": exercise_id,
                        "set_index": set_index,
                        "load_kg": load_kg,
                        "reps": reps,
                        "rir": rir,
                        "velocity": velocity,
                        "source": source,
                        "performed_at": performed_at,
                        # Preserve sensor data with the rejection: a refused late set must not
                        # lose its per-rep velocities (WP2.3).
            "rep_velocities": rep_velocities,
        })
        if not exercise_id:
            raise ValueError("exercise_id is required")
        if source not in {"manual", "import", "device"}:
            raise ValueError("source must be manual, import or device")
        if origin_device_id is not None and (
            not isinstance(origin_device_id, str) or not origin_device_id.strip()
        ):
            raise ValueError("origin_device_id must be a non-empty string")
        if set_index is None:
            if operation_id:
                replay = conn.execute(
                    "SELECT ws.set_index, ws.exercise_id FROM workout_set ws "
                    "JOIN workout_event we ON we.target_set_id = ws.set_id "
                    "WHERE we.workout_id = ? AND we.event_type IN ('add_set', ?) "
                    "AND json_extract(we.payload_json, '$.operation_id') = ? "
                    "ORDER BY we.event_id DESC LIMIT 1",
                    (workout_id, reconciliation.EVENT_LATE_SET, operation_id),
                ).fetchone()
                if replay is not None:
                    if str(replay["exercise_id"]) != exercise_id:
                        raise SetIndexConflict(
                            "set_index_conflict: operation id already names a different set"
                        )
                    set_index = int(replay["set_index"])
            if set_index is None:
                row = conn.execute(
                    "SELECT COALESCE(MAX(set_index), 0) AS n FROM workout_set "
                    "WHERE workout_id = ? AND exercise_id = ?",
                    (workout_id, exercise_id),
                ).fetchone()
                set_index = int(row["n"]) + 1
        set_index = int(set_index)
        if set_index < 1:
            raise ValueError("set_index must be positive")
        rep_detail = _rep_velocity_detail(reps, rep_velocities)
        if rep_detail and velocity is None:
            velocity = round(
                sum(item["velocity_mps"] for item in rep_detail) / len(rep_detail), 3
            )
        item_index, substitutes_index = _set_attribution(
            workout, exercise_id, plan_item_index, substitutes_plan_item_index
        )
        performed = _parse(performed_at)
        if performed_at is not None:
            start = _parse(workout.get("started_at"))
            now = dt.datetime.now(dt.UTC)
            if performed is None:
                raise ValueError("performed_at must be an ISO-8601 timestamp")
            if start is not None and performed < start:
                raise ValueError("performed_at must not be before the workout start")
            if performed > now + dt.timedelta(
                minutes=performed_future_tolerance_minutes
            ):
                raise ValueError("performed_at must not be in the future")
        existing = conn.execute(
            "SELECT * FROM workout_set WHERE workout_id = ? AND exercise_id = ? "
            "AND set_index = ?",
            (workout_id, exercise_id, set_index),
        ).fetchone()
        if existing is not None:
            if _set_payload_matches(
                conn, existing,
                workout_id=workout_id,
                exercise_id=exercise_id,
                set_index=set_index,
                load_kg=load_kg,
                reps=reps,
                rir=rir,
                velocity=velocity,
                rep_detail=rep_detail,
                source=source,
                item_index=item_index,
                substitutes_index=substitutes_index,
                performed=performed,
                origin_device_id=origin_device_id,
            ):
                return _get_required(conn, workout_id)
            raise SetIndexConflict(
                "set_index_conflict: a different set already uses this exercise and index"
            )
        cursor = conn.execute(
            """
            INSERT INTO workout_set
                (workout_id, exercise_id, set_index, load_kg, reps, rir, velocity, source,
                 prescription_item_index, substitutes_plan_item_index, created_at,
                 origin_device_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (workout_id, exercise_id, set_index, load_kg, reps, rir, velocity, source,
             item_index, substitutes_index,
             performed.astimezone(dt.UTC).isoformat(timespec="milliseconds")
             if performed is not None else _now(),
             origin_device_id),
        )
        if late_applied:
            stored = conn.execute(
                "SELECT * FROM workout_set WHERE set_id = ?", (int(cursor.lastrowid),)
            ).fetchone()
            _materialise_late_set(conn, workout, dict(stored))
            late_payload = {"exercise_id": exercise_id, "set_index": set_index,
                            "applied_at": _now()}
            if operation_id:
                late_payload["operation_id"] = operation_id
            _event(conn, workout_id, reconciliation.EVENT_LATE_SET,
                   late_payload,
                   target_set_id=int(cursor.lastrowid))
        else:
            add_payload = {"exercise_id": exercise_id, "set_index": set_index}
            if operation_id:
                add_payload["operation_id"] = operation_id
            _event(conn, workout_id, "add_set", add_payload,
                   target_set_id=int(cursor.lastrowid))
        _touch(conn, workout_id)
        if rep_detail:
            _append_reps(
                conn, workout_id, int(cursor.lastrowid), rep_detail,
                source=source,
            )
    return _get_required(conn, workout_id)


def matching_set(
    conn,
    workout_id: str,
    *,
    exercise_id: str,
    load_kg: float | None = None,
    reps: int | None = None,
    rir: int | None = None,
    velocity: float | None = None,
    source: str = "manual",
    set_index: int | None = None,
    plan_item_index: int | None = None,
    substitutes_plan_item_index: int | None = None,
    rep_velocities: list[dict] | None = None,
    performed_at: str | None = None,
    origin_device_id: str | None = None,
) -> dict | None:
    """Return the workout when this exact set is already recorded, else None.

    Read-only counterpart of add_set's replay check. Preserved replay can arrive after the
    stored receipt expired and the session has since completed; when the set is already there
    the replay is acknowledged instead of being refused as new late work or duplicated. It
    never appends or mutates, and a set without an explicit index cannot be identified, so it
    returns None for the caller to apply the normal rules.
    """
    if not exercise_id or set_index is None:
        return None
    workout = get(conn, workout_id)
    if workout is None:
        return None
    set_index = int(set_index)
    if set_index < 1:
        return None
    if origin_device_id is not None and (
        not isinstance(origin_device_id, str) or not origin_device_id.strip()
    ):
        return None
    rep_detail = _rep_velocity_detail(reps, rep_velocities)
    if rep_detail and velocity is None:
        velocity = round(
            sum(item["velocity_mps"] for item in rep_detail) / len(rep_detail), 3
        )
    item_index, substitutes_index = _set_attribution(
        workout, exercise_id, plan_item_index, substitutes_plan_item_index
    )
    performed = _parse(performed_at) if performed_at is not None else None
    if performed_at is not None and performed is None:
        return None
    existing = conn.execute(
        "SELECT * FROM workout_set WHERE workout_id = ? AND exercise_id = ? "
        "AND set_index = ?",
        (workout_id, exercise_id, set_index),
    ).fetchone()
    if existing is None:
        return None
    if not _set_payload_matches(
        conn, existing,
        workout_id=workout_id,
        exercise_id=exercise_id,
        set_index=set_index,
        load_kg=load_kg,
        reps=reps,
        rir=rir,
        velocity=velocity,
        rep_detail=rep_detail,
        source=source,
        item_index=item_index,
        substitutes_index=substitutes_index,
        performed=performed,
        origin_device_id=origin_device_id,
    ):
        return None
    return workout


def removed_set(conn, workout_id: str, set_id: int) -> dict | None:
    """Return the workout when the set exists but is currently removed, else None.

    Read-only backstop for a remove replay whose receipt has expired: repeating an already
    applied removal must not append another remove_set event, and a preserved replay on a
    completed session is acknowledged instead of refused. A set that was restored after its
    removal is visible again, so a new removal is still a real change.
    """
    workout = get(conn, workout_id)
    if workout is None:
        return None
    row = conn.execute(
        "SELECT 1 FROM workout_set WHERE workout_id = ? AND set_id = ?",
        (workout_id, int(set_id)),
    ).fetchone()
    if row is None:
        return None
    if any(int(item["set_id"]) == int(set_id) for item in _sets(conn, workout_id)):
        return None
    return workout


class _Unset:
    """Sentinel distinguishing an omitted correction field from an explicit null."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "UNSET"


UNSET = _Unset()


def _validate_correction_number(label: str, value, *, integer: bool,
                                minimum: float, maximum: float | None = None):
    """Validate one supplied correction value, mirroring manual set entry bounds.

    Booleans are not numbers here (``True`` is not a 1 kg load), NaN/Infinity are
    rejected so they can never be stored or emitted as invalid JSON, and there is no
    upper bound beyond the RIR scale, matching the rest of the server. Zero reps is
    deliberate and valid.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    if not math.isfinite(value):
        raise ValueError(f"{label} must be finite")
    if integer and int(value) != value:
        raise ValueError(f"{label} must be an integer")
    if value < minimum:
        raise ValueError(f"{label} cannot be negative")
    if maximum is not None and value > maximum:
        raise ValueError(f"{label} must be {int(minimum)}-{int(maximum)}")
    return int(value) if integer else float(value)


def update_set(
    conn,
    workout_id: str,
    set_id: int,
    *,
    exercise_id: str | _Unset = UNSET,
    load_kg: float | None | _Unset = UNSET,
    reps: int | _Unset = UNSET,
    rir: int | None | _Unset = UNSET,
    velocity: float | None | _Unset = UNSET,
    late: bool = False,
) -> dict:
    """Append a correction event for an actual set; the base row is never mutated.

    Partial by construction: an omitted field keeps its current value and is absent
    from the event payload. An explicit ``None`` clears only the nullable measurements
    (``load_kg``, ``rir``, ``velocity``); ``reps`` and ``exercise_id`` cannot be
    cleared, only replaced. Supplied values are validated before anything is written,
    and a supplied ``exercise_id`` must resolve against the taxonomy.
    """
    supplied: dict[str, object] = {}
    if exercise_id is not UNSET:
        if not isinstance(exercise_id, str):
            raise ValueError("exercise_id is required")
        supplied["exercise_id"] = _validate_exercise(exercise_id)
    if load_kg is not UNSET:
        supplied["load_kg"] = None if load_kg is None else _validate_correction_number(
            "load_kg", load_kg, integer=False, minimum=0)
    if reps is not UNSET:
        if reps is None:
            raise ValueError("reps cannot be cleared; omit it to keep the current value")
        supplied["reps"] = _validate_correction_number(
            "reps", reps, integer=True, minimum=0)
    if rir is not UNSET:
        supplied["rir"] = None if rir is None else _validate_correction_number(
            "rir", rir, integer=True, minimum=0, maximum=6)
    if velocity is not UNSET:
        supplied["velocity"] = None if velocity is None else _validate_correction_number(
            "velocity", velocity, integer=False, minimum=0)
    if not supplied:
        raise ValueError("no correction fields supplied")
    with db.transaction(conn):
        workout = get(conn, workout_id)
        if workout is None:
            raise ValueError("workout not found")
        late_applied = _late_window(conn, workout, late, {
            "set_id": int(set_id), **supplied,
        })
        row = conn.execute(
            "SELECT set_id FROM workout_set WHERE workout_id = ? AND set_id = ?",
            (workout_id, int(set_id)),
        ).fetchone()
        if row is None:
            raise ValueError("set not found")
        visible = _sets(conn, workout_id)
        current = next(
            (item for item in visible if int(item["set_id"]) == int(set_id)), None)
        if current is None:
            # The set exists but was removed; a correction must never resurrect it.
            if not late_applied:
                raise ValueError("set not found")
            raise reconciliation.Rejected(
                "that set was removed; a correction cannot restore it",
                {"set_id": int(set_id), **supplied},
                reason="set_removed",
            )
        if "exercise_id" in supplied and supplied["exercise_id"] != current["exercise_id"]:
            clash = any(
                int(item["set_id"]) != int(set_id)
                and item["exercise_id"] == supplied["exercise_id"]
                and int(item["set_index"]) == int(current["set_index"])
                for item in visible
            )
            if clash:
                raise ValueError(
                    "another set already holds that exercise and set index")
        _event(
            conn, workout_id, "update_set",
            {**supplied, "late": late_applied}, target_set_id=int(set_id),
        )
        # A correction is a sign of life: without this, a long session whose last action was
        # fixing a set could look idle to the warning and abandonment sweep. add_set and
        # remove_set touch.
        _touch(conn, workout_id)
        if late_applied:
            _repair_late_set(conn, workout_id, int(set_id))
        return _get_required(conn, workout_id)


def remove_set(conn, workout_id: str, set_id: int, *, late: bool = False) -> dict:
    with db.transaction(conn):
        workout = get(conn, workout_id)
        if workout is None:
            raise ValueError("workout not found")
        # A remove is an idempotent state transition. In particular, an expired
        # idempotency receipt must not append a second remove_set audit event.
        replay = removed_set(conn, workout_id, set_id)
        if replay is not None:
            return replay
        late_applied = _late_window(conn, workout, late, {"set_id": int(set_id)})
        row = conn.execute(
            "SELECT set_id FROM workout_set WHERE workout_id = ? AND set_id = ?",
            (workout_id, set_id),
        ).fetchone()
        if row is None:
            raise ValueError("set not found")
        _event(conn, workout_id, "remove_set",
               {"set_id": int(set_id), "late": late_applied},
               target_set_id=int(set_id))
        if late_applied:
            _repair_late_set(conn, workout_id, int(set_id), removed=True)
        _touch(conn, workout_id)
        return _get_required(conn, workout_id)


def _validate_exercise(exercise_id: str) -> str:
    exercise_id = str(exercise_id or "").strip()
    if not exercise_id:
        raise ValueError("exercise_id is required")
    if exercise_id not in exercises.taxonomy().entities:
        raise ValueError(f"unknown exercise: {exercise_id}")
    return exercise_id


def _row_plan_identity(workout: Mapping[str, Any], row: Mapping[str, Any]) -> int | None:
    """Resolve a stored set against the workout's current plan snapshot.

    The identity rules live in strength_coach.domain.plan_identity so adherence analysis can
    resolve a set against the original and final plans without a second implementation.
    """
    return row_plan_identity(
        list((workout.get("plan") or {}).get("items") or []), row
    )


EXECUTION_CHANGE_TYPES = ("substitution", "addition")


def _plan_item_identity(items, item_index: int) -> tuple[int, Mapping[str, Any]]:
    """Resolve a frozen plan item identity, never a display position guess."""
    for position, item in enumerate(items):
        identity = _item_identity(item, position)
        if identity == int(item_index):
            return identity, item
    raise ValueError("plan item index does not name a plan item")


def _change_events(conn, workout_id: str) -> list[dict[str, Any]]:
    events = []
    for row in conn.execute(
        "SELECT event_id, event_type, payload_json, created_at FROM workout_event "
        "WHERE workout_id = ? AND event_type IN ('substitution', 'addition') "
        "ORDER BY event_id",
        (workout_id,),
    ):
        events.append({
            "event_id": int(row["event_id"]),
            "kind": str(row["event_type"]),
            "created_at": row["created_at"],
            **json.loads(row["payload_json"] or "{}"),
        })
    return events


def execution_view(conn, workout_id: str) -> dict[str, Any]:
    """Current execution substitutions and additions with their watermark.

    The view is a live hint, never the record: a performed set carries its own exercise and
    attribution, so a change whose event never arrives, or arrives after the sets, loses
    nothing. The watermark is the latest change event identity, which is monotonic per
    workout; a watch applies a payload only when it is at least as new as its local one
    (DEC-RESOLVER-23).
    """
    events = _change_events(conn, workout_id)
    substitutions: dict[int, dict[str, Any]] = {}
    additions: list[dict[str, Any]] = []
    for event in events:
        if event["kind"] == "substitution":
            substitutions[int(event["plan_item_index"])] = event
        else:
            additions.append(event)
    return {
        "workout_id": workout_id,
        "watermark": max((event["event_id"] for event in events), default=0),
        "substitutions": [substitutions[index] for index in sorted(substitutions)],
        "additions": additions,
    }


def _change_prefill(
    conn,
    *,
    workout: Mapping[str, Any],
    exercise_id: str,
    sets: int,
    reps_low: int,
    reps_high: int,
    rir_target: int | None,
    rest_s: int | None,
    essential: bool,
    order_index: int,
    supplied: float | None = None,
    catalogue: Mapping[str, Any] | None = None,
    groups: list[Mapping[str, Any]] | None = None,
    catalogue_attempted: bool = False,
) -> dict[str, Any]:
    """Resolve the change's prefill, or record why there is none.

    Preferred path (D9): the phone applies the load catalogue it was issued and sends the value
    it showed. The server verifies it against that same snapshot and records the outcome; a
    mismatch never blocks the change, it records both numbers so the drift is visible.

    A client that sends a catalogue version with no value records a catalogue miss. A client that
    sends neither asks the server to solve (DEC-RESOLVER-23).
    """
    if supplied is not None:
        from strength_coach.prescribe import catalogue as catalogue_mod

        resolved = catalogue_mod.prescription_from_catalogue(
            catalogue,
            exercise_id=exercise_id,
            essential=essential,
            reps_low=reps_low,
            rir=rir_target,
            sets=sets,
            groups=groups,
        )
        expected = resolved["load_kg"]
        verified = expected is not None and abs(float(supplied) - expected) <= 1e-6
        result: dict[str, Any] = {
            "prefill_load_kg": float(supplied),
            "prefill_reason": "client_applied",
            "prefill_source": resolved["prefill_source"],
            # Which path produced the prescription, so the record can always explain itself.
            "resolved_by": "catalogue",
            # The replacement's own set count and per-group loads: a substitution keeps the
            # slot's shape, and the event has to say so or the client would show its own guess.
            "sets": int(resolved["sets"]),
            "set_groups": resolved["set_groups"],
            "top_set": resolved["top_set"],
            "prefill_verified": verified,
        }
        if resolved.get("vbt_target"):
            result["vbt_target"] = resolved["vbt_target"]
        if expected is not None:
            result["prefill_expected_load_kg"] = float(expected)
        if not verified:
            result["prefill_mismatch_reason"] = (
                "value_differs" if expected is not None else resolved["reason"]
            )
        return result
    if catalogue_attempted:
        from strength_coach.prescribe import catalogue as catalogue_mod

        resolved = catalogue_mod.prescription_from_catalogue(
            catalogue, exercise_id=exercise_id, essential=essential,
            reps_low=reps_low, rir=rir_target, sets=sets, groups=groups,
        )
        return {
            "prefill_load_kg": None,
            "prefill_reason": resolved["reason"] or "no_catalogue_prefill",
            "prefill_source": resolved["prefill_source"],
            "resolved_by": "catalogue",
            "sets": int(resolved["sets"]),
            "set_groups": resolved["set_groups"],
            "top_set": resolved["top_set"],
        }
    from strength_coach.prescribe import engine as prescribe_engine

    solved, warnings, _ = prescribe_engine.resolve_replacement(
        conn,
        for_date=str(workout["for_date"]),
        session_type=str(workout["session_type"]),
        exercise_id=exercise_id,
        sets=sets,
        reps_low=reps_low,
        reps_high=reps_high,
        rir_target=rir_target,
        rest_s=rest_s,
        essential=essential,
        order_index=order_index,
    )
    from strength_coach.prescribe import catalogue as catalogue_mod

    shape = catalogue_mod.shape_from_base(
        groups,
        e1rm_kg=solved.e1rm_kg,
        load_kg=solved.load_kg,
        increment_kg=float(solved.rounding_increment_kg or 0),
    )
    if solved.load_kg is None:
        return {
            "prefill_load_kg": None,
            "prefill_reason": solved.unknown_load_reason or "no_usable_load",
            "prefill_source": "none",
            "resolved_by": "server",
            "sets": int(solved.sets),
            "set_groups": shape,
            "top_set": {"status": "not_applicable", "reason_code": "substituted"},
            "warnings": list(warnings),
        }
    result: dict[str, Any] = {
        "prefill_load_kg": float(solved.load_kg),
        "prefill_reason": "solved",
        # The server solve may have capped the sets through the erector dose; the event carries
        # the replacement's own count and the slot's shape rather than discarding them (WP1.2).
        "prefill_source": "server_solve",
        "resolved_by": "server",
        "sets": int(solved.sets),
        "set_groups": shape,
        "top_set": {"status": "not_applicable", "reason_code": "substituted"},
        "warnings": list(warnings),
    }
    if solved.vbt is not None:
        result["vbt"] = {
            "target_mps": solved.vbt.target_mps,
            "low_mps": solved.vbt.low_mps,
            "high_mps": solved.vbt.high_mps,
            "rep_count": solved.vbt.rep_count,
            "rir_low": solved.vbt.rir_low,
            "rir_high": solved.vbt.rir_high,
            "scope": solved.vbt.scope,
            "n_sets": solved.vbt.n_sets,
            "n_sessions": solved.vbt.n_sessions,
            "calibration_id": solved.vbt.calibration_id,
        }
    return result


def _change_matches_payload(
    stored: Mapping[str, Any],
    *,
    kind: str,
    exercise_id: str,
    reps_low: int,
    reps_high: int,
    rir_target: int | None,
    slot_key: Mapping[str, Any],
) -> bool:
    """Compare the canonical request fields, never the server-solved prefill."""
    return (
        stored.get("exercise_id") == exercise_id
        and stored.get("reps_low") == reps_low
        and stored.get("reps_high") == reps_high
        and stored.get("rir_target") == rir_target
        and all(stored.get(key) == value for key, value in slot_key.items())
    )


def _same_substitute(
    row: Mapping[str, Any], plan_item_index: int, exercise_id: str
) -> bool:
    """True when one performed set is an annotated substitution to this exercise.

    Both columns carry the slot for an annotated substitution (DEC-RESOLVER-23). A set
    attributed only by `prescription_item_index` is planned work, and a set annotated to a
    different exercise is a different substitution: neither may be relabelled by a late event.
    """
    substituted = row["substitutes_plan_item_index"]
    if substituted is None:
        return False
    try:
        slot = int(substituted)
    except (TypeError, ValueError):
        return False
    return slot == int(plan_item_index) and str(row["exercise_id"]) == exercise_id


def record_execution_change(
    conn,
    workout_id: str,
    *,
    client_event_id: str,
    kind: str,
    exercise_id: str,
    plan_item_index: int | None = None,
    after_item_index: int | None = None,
    reps_low: int | None = None,
    reps_high: int | None = None,
    rir_target: int | None = None,
    prefill_load_kg: float | None = None,
    catalogue: Mapping[str, Any] | None = None,
    catalogue_attempted: bool = False,
    device_id: str | None = None,
) -> dict[str, Any]:
    """Append one execution substitution or addition and return the current view.

    A substitution takes its shape from the frozen plan item and a load solved from the
    replacement's own history; an addition takes the athlete's reps/RIR and the same solver.
    Duplicating a client_event_id returns the view unchanged, and reusing it for different
    content is rejected, so a delayed replay can never rewrite history. A substitution whose
    response was lost is confirmed late when every set already on the slot is an annotated
    substitution to the same exercise; any planned or different-substitute set still rejects
    it, because the replacement never takes over a partly completed slot.

    An addition may arrive after the session was completed, inside its open reconciliation
    window: the work was done, and D8 keeps a completed session from discarding it. It records
    `late: true`. A substitution after completion is still refused, and a closed window raises
    `reconciliation.WindowClosed` so the caller can preserve the arrival.
    """
    if kind not in EXECUTION_CHANGE_TYPES:
        raise ValueError("kind must be substitution or addition")
    try:
        parsed = str(uuid.UUID(str(client_event_id)))
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("event_id must be a UUID") from exc
    # Status, plan identity, client-id idempotency, the performed-slot check, the solved
    # payload and the insert must be one decision. BEGIN IMMEDIATE serialises this against
    # a concurrent set recording, so a substitution can never be slipped in after the slot
    # was performed, and a duplicate event id is always compared with its stored payload.
    with db.transaction(conn):
        workout = get(conn, workout_id)
        if workout is None:
            raise ValueError("workout not found")
        # A late addition may still arrive after the phone finished; it is accepted only inside
        # an open reconciliation window (D8). Nothing else may arrive after completion: a
        # substitution would rewrite a settled slot, and a closed window preserves the arrival
        # instead of deleting it. A live session is unaffected.
        late_applied = _late_window(
            conn,
            workout,
            kind == "addition",
            {
                "client_event_id": parsed,
                "kind": kind,
                "exercise_id": exercise_id,
                "plan_item_index": plan_item_index,
                "after_item_index": after_item_index,
                "reps_low": reps_low,
                "reps_high": reps_high,
                "rir_target": rir_target,
                "prefill_load_kg": prefill_load_kg,
            },
        )
        exercise_id = _validate_exercise(exercise_id)
        items = list((workout.get("plan") or {}).get("items") or [])
        if kind == "substitution":
            if after_item_index is not None:
                raise ValueError("after_item_index applies only to an addition")
            if plan_item_index is None:
                raise ValueError("plan_item_index is required for a substitution")
            identity, item = _plan_item_identity(items, plan_item_index)
            if str(item.get("exercise_id")) == exercise_id:
                raise ValueError("a substitution must name a different exercise")
            sets = int(item.get("sets") or 1)
            low = int(item.get("reps_low") or 1)
            high = int(item.get("reps_high") or low)
            rir = item.get("rir_target")
            rest_s = item.get("rest_s")
            essential = bool(item.get("essential"))
            order_index = identity
            slot_key = {"plan_item_index": identity}
        else:
            rir = None
            if plan_item_index is not None:
                raise ValueError("plan_item_index applies only to a substitution")
            if after_item_index is None:
                raise ValueError("after_item_index is required for an addition")
            identity, item = _plan_item_identity(items, after_item_index)
            low = 1 if reps_low is None else int(reps_low)
            high = low if reps_high is None else int(reps_high)
            if not 1 <= low <= high <= 50:
                raise ValueError("reps_low and reps_high must be 1-50 with low <= high")
            if rir_target is not None and not 0 <= int(rir_target) <= 10:
                raise ValueError("rir_target must be 0-10")
            sets = 1
            rest_s = item.get("rest_s")
            essential = False
            order_index = identity
            slot_key = {"after_item_index": identity}
        effective_rir = rir_target if kind == "addition" else rir

        existing = conn.execute(
            "SELECT event_id, event_type, payload_json FROM workout_event "
            "WHERE workout_id = ? AND json_extract(payload_json, '$.client_event_id') = ?",
            (workout_id, parsed),
        ).fetchone()
        if existing is not None:
            stored = json.loads(existing["payload_json"] or "{}")
            if (
                str(existing["event_type"]) != kind
                or not _change_matches_payload(
                    stored,
                    kind=kind,
                    exercise_id=exercise_id,
                    reps_low=low,
                    reps_high=high,
                    rir_target=effective_rir,
                    slot_key=slot_key,
                )
            ):
                raise ValueError("event_id was already used for a different change")
            return execution_view(conn, workout_id)

        late_confirmation = False
        if kind == "substitution":
            performed = conn.execute(
                "SELECT exercise_id, prescription_item_index, "
                "substitutes_plan_item_index FROM workout_set "
                "WHERE workout_id = ? AND "
                "(prescription_item_index = ? OR substitutes_plan_item_index = ?)",
                (workout_id, identity, identity),
            ).fetchall()
            if performed:
                # A change whose response was lost can arrive after the sets it already
                # produced. Confirm it only when every set on the slot is an annotated
                # substitution to this same exercise; a planned set or a different
                # substitute means the slot was performed as something else, so the late
                # event must not take it over.
                if not all(
                    _same_substitute(row, identity, exercise_id)
                    for row in performed
                ):
                    raise ValueError(
                        "cannot substitute a plan item after sets have been logged"
                    )
                late_confirmation = True

        prefill = _change_prefill(
            conn,
            workout=workout,
            exercise_id=exercise_id,
            sets=sets,
            reps_low=low,
            reps_high=high,
            rir_target=effective_rir,
            rest_s=rest_s,
            essential=essential,
            order_index=order_index,
            supplied=prefill_load_kg,
            catalogue=catalogue,
            catalogue_attempted=catalogue_attempted,
            # A substitution keeps the slot's structure; an addition has no plan slot to inherit.
            groups=(
                list(item.get("set_groups") or []) if kind == "substitution" else []
            ),
        )
        payload = {
            "client_event_id": parsed,
            "exercise_id": exercise_id,
            "reps_low": low,
            "reps_high": high,
            "rir_target": effective_rir,
            **slot_key,
            **prefill,
        }
        if late_applied:
            # Audit only: the addition arrived after the session was completed.
            payload["late"] = True
        if late_confirmation:
            # Audit only: this event confirms sets that were already annotated to it.
            payload["late_confirmation"] = True
        if device_id:
            payload["device_id"] = str(device_id)
        try:
            _event(conn, workout_id, kind, payload)
        except sqlite3.IntegrityError as exc:
            # Defensive only: BEGIN IMMEDIATE already serialised the client-id check with this
            # insert. If an out-of-band writer somehow stored the id first, compare the committed
            # payload so a true replay returns the view and a conflicting one is rejected.
            stored_row = conn.execute(
                "SELECT event_type, payload_json FROM workout_event "
                "WHERE workout_id = ? AND "
                "json_extract(payload_json, '$.client_event_id') = ?",
                (workout_id, parsed),
            ).fetchone()
            if stored_row is None:
                raise
            stored = json.loads(stored_row["payload_json"] or "{}")
            if (
                str(stored_row["event_type"]) != kind
                or not _change_matches_payload(
                    stored,
                    kind=kind,
                    exercise_id=exercise_id,
                    reps_low=low,
                    reps_high=high,
                    rir_target=effective_rir,
                    slot_key=slot_key,
                )
            ):
                raise ValueError(
                    "event_id was already used for a different change"
                ) from exc
            return execution_view(conn, workout_id)
        _touch(conn, workout_id)
    return execution_view(conn, workout_id)


IMPORT_HEADER = ["exercise", "set", "rpe", "value", "weight", "reps"]
REP_HEADER = ["exercise name", "set number", "metric name", "rep number", "velocity"]
REP_METRIC = "mean concentric velocity"


def _unit_float(value: object, unit: str) -> float | None:
    text = str(value or "").strip().lower().replace(" ", "")
    if text in {"", "???", "?", "nan", "none"}:
        return None
    if text.endswith(unit):
        text = text[:-len(unit)]
    return float(text)


def _rpe_to_rir(value: str) -> tuple[int | None, bool]:
    """Convert per-set RPE to the app's integer RIR.

    rir = 10 - rpe; floor fractions; cap anything above 6 at 6 and mark it as a warm-up.
    The cap is deliberate: RIR 6 is the app's warm-up marker (DEC-RIR-01), not a hard set.
    """
    text = str(value or "").strip()
    if text in {"", "???", "?"}:
        return None, False
    rpe = float(text)
    if not 0 <= rpe <= 10:
        raise ValueError(f"RPE out of range: {value}")
    raw = 10.0 - rpe
    capped = raw > 6
    rir = min(6, int(math.floor(raw)))
    if rir < 0:
        raise ValueError(f"RPE out of range: {value}")
    return rir, capped or rir == 6


def parse_import(text: str) -> dict:
    """Parse the pasted/uploaded CSV into actual-workout rows.

    No date is present: this parser is for an active workout, not historical backfill.
    Unknown exercises are returned with exercise_id None so the caller can map or add them.
    """
    cleaned = text.lstrip("\ufeff").strip()
    if not cleaned:
        raise ValueError("CSV is empty")
    reader = csv.DictReader(io.StringIO(cleaned))
    fields = [str(name or "").strip().lower() for name in (reader.fieldnames or [])]
    missing = [name for name in IMPORT_HEADER if name not in fields]
    if missing:
        raise ValueError("missing CSV column(s): " + ", ".join(missing))
    # DictReader keys keep the original spelling; make access case-insensitive.
    key_map = {str(name).strip().lower(): name for name in (reader.fieldnames or [])}
    rows = []
    errors = []
    for line_no, raw in enumerate(reader, start=2):
        try:
            exercise_name = str(raw.get(key_map["exercise"]) or "").strip()
            exercise_id = exercises.canonical_id(exercise_name)
            set_index = int(str(raw.get(key_map["set"])).strip())
            reps = int(str(raw.get(key_map["reps"])).strip())
            rpe = raw.get(key_map["rpe"])
            rir, warmup = _rpe_to_rir(str(rpe))
            value = raw.get(key_map["value"])
            velocity = _unit_float(value, "m/s")
            weight = raw.get(key_map["weight"])
            load = _unit_float(weight, "kg")
            row = {
                "line": line_no,
                "exercise": exercise_name,
                "exercise_id": exercise_id,
                "set_index": set_index,
                "rpe": None if str(rpe).strip() in {"", "???", "?"} else float(cast(Any, rpe)),
                "rir": rir,
                "warmup": bool(warmup),
                "velocity_mps": velocity,
                "load_kg": load,
                "reps": reps,
            }
            if exercise_id is None:
                errors.append({"line": line_no, "error": f"unknown exercise: {exercise_name}"})
            if set_index < 1 or reps < 0:
                errors.append({"line": line_no, "error": "set must be positive and reps non-negative"})
            rows.append(row)
        except (TypeError, ValueError) as exc:
            errors.append({"line": line_no, "error": str(exc)})
    seen = set()
    for row in rows:
        key = (row.get("exercise_id"), row.get("set_index"))
        if key in seen:
            errors.append({"line": row["line"], "error": f"duplicate exercise/set: {row['exercise']} set {row['set_index']}"})
        seen.add(key)
    return {"rows": rows, "errors": errors}


def parse_rep_import(text: str) -> dict:
    """Parse the optional per-rep CSV without requiring it.

    One blank Rep Number row is the set mean; numbered rows are rep samples. The table is
    joined to the main CSV by canonical exercise + set index; it never creates a set on its own.
    """
    cleaned = (text or "").lstrip("﻿").strip()
    if not cleaned:
        return {"sets": [], "errors": []}
    reader = csv.DictReader(io.StringIO(cleaned))
    fields = [str(name or "").strip().lower() for name in (reader.fieldnames or [])]
    missing = [name for name in REP_HEADER if name not in fields]
    if missing:
        raise ValueError("missing per-rep column(s): " + ", ".join(missing))
    key_map = {str(name).strip().lower(): name for name in (reader.fieldnames or [])}
    grouped: dict[tuple[str, int], dict] = {}
    errors: list[dict] = []
    for line_no, raw in enumerate(reader, start=2):
        try:
            exercise_name = str(raw.get(key_map["exercise name"]) or "").strip()
            exercise_id = exercises.canonical_id(exercise_name)
            set_index = int(str(raw.get(key_map["set number"])).strip())
            metric = str(raw.get(key_map["metric name"]) or "").strip().lower()
            rep_text = str(raw.get(key_map["rep number"]) or "").strip()
            velocity = _unit_float(raw.get(key_map["velocity"]), "m/s")
            if exercise_id is None:
                errors.append({"line": line_no, "error": f"unknown exercise: {exercise_name}"})
                continue
            if set_index < 1:
                errors.append({"line": line_no, "error": "set number must be positive"})
                continue
            if metric != REP_METRIC:
                errors.append({
                    "line": line_no,
                    "error": f"unsupported metric: {metric or '(blank)'}; expected {REP_METRIC}",
                })
                continue
            if velocity is None:
                errors.append({"line": line_no, "error": "velocity is required"})
                continue
            key = (str(exercise_id), set_index)
            group = grouped.setdefault(key, {
                "line": line_no,
                "exercise": exercise_name,
                "exercise_id": str(exercise_id),
                "set_index": set_index,
                "mean": None,
                "reps": {},
                "metrics": set(),
            })
            group["metrics"].add(metric)
            if rep_text in {"", "???", "?"}:
                if group["mean"] is not None:
                    errors.append({"line": line_no, "error": "duplicate set-mean row"})
                else:
                    group["mean"] = velocity
                continue
            rep_index = int(rep_text)
            if rep_index < 1:
                errors.append({"line": line_no, "error": "rep number must be positive"})
                continue
            if rep_index in group["reps"]:
                errors.append({
                    "line": line_no,
                    "error": f"duplicate rep {rep_index} for {exercise_name} set {set_index}",
                })
                continue
            group["reps"][rep_index] = velocity
        except (TypeError, ValueError) as exc:
            errors.append({"line": line_no, "error": str(exc)})
    sets = []
    for group in grouped.values():
        if len(group["metrics"]) > 1:
            errors.append({
                "line": group["line"],
                "error": f"mixed metrics for {group['exercise']} set {group['set_index']}",
            })
        sets.append({
            "line": group["line"],
            "exercise": group["exercise"],
            "exercise_id": group["exercise_id"],
            "set_index": group["set_index"],
            "mean": group["mean"],
            "reps": [
                {"rep_index": index, "velocity_mps": velocity}
                for index, velocity in sorted(group["reps"].items())
            ],
        })
    sets.sort(key=lambda item: (item["exercise_id"], item["set_index"]))
    return {"sets": sets, "errors": errors}


def import_csv(conn, workout_id: str, text: str, *, apply: bool = False,
               rep_text: str | None = None) -> dict:
    """Preview or apply the workout CSV. Apply replaces same exercise/set, never appends a duplicate."""
    workout = get(conn, workout_id)
    if workout is None:
        raise ValueError("workout not found")
    if workout["status"] != "in_progress" and apply:
        raise ValueError("workout is not in progress")
    parsed = parse_import(text)
    rep_parsed = parse_rep_import(rep_text or "")
    parsed["rep"] = rep_parsed
    parsed["errors"].extend(rep_parsed["errors"])
    active_sets = _sets(conn, workout_id)
    plan_ids = {
        str(item.get("exercise_id"))
        for item in (workout.get("plan") or {}).get("items") or []
    }
    main_by_key = {
        (str(row["exercise_id"]), int(row["set_index"])): row
        for row in parsed["rows"]
        if row.get("exercise_id")
    }
    for rep_set in rep_parsed["sets"]:
        match = main_by_key.get((rep_set["exercise_id"], int(rep_set["set_index"])))
        label = f"{rep_set['exercise']} set {rep_set['set_index']}"
        if match is None:
            parsed["errors"].append({
                "line": rep_set["line"],
                "error": f"per-rep set has no matching set row: {label}",
            })
            continue
        if len(rep_set["reps"]) > int(match["reps"]):
            parsed["errors"].append({
                "line": rep_set["line"],
                "error": f"per-rep count exceeds Reps for {label}",
            })
            continue
        too_high = [
            item["rep_index"] for item in rep_set["reps"]
            if int(item["rep_index"]) > int(match["reps"])
        ]
        if too_high:
            parsed["errors"].append({
                "line": rep_set["line"],
                "error": f"rep number {max(too_high)} exceeds Reps for {label}",
            })
            continue
        reps = list(rep_set["reps"])
        mean = rep_set["mean"]
        if reps and mean is None:
            mean = sum(item["velocity_mps"] for item in reps) / len(reps)
            mean_source = "derived"
        else:
            mean_source = "logged_mean"
        if match.get("velocity_mps") is None and mean is not None:
            match["velocity_mps"] = round(float(mean), 3)
            match["velocity_source"] = mean_source
        elif (match.get("velocity_mps") is not None and mean is not None
              and abs(float(match["velocity_mps"]) - float(mean)) > 0.01):
            match.setdefault("warnings", []).append(
                f"set mean {match['velocity_mps']:.3f} differs from per-rep mean {mean:.3f}"
            )
        if reps:
            match["rep_velocities"] = reps
            match["rep_mean"] = round(float(mean), 3) if mean is not None else None
            match["rep_mean_source"] = mean_source
    for row in parsed["rows"]:
        row["plan_new"] = bool(row["exercise_id"] and row["exercise_id"] not in plan_ids)
        existing = next(
            (item for item in active_sets
             if item.get("exercise_id") == row["exercise_id"]
             and int(item.get("set_index") or 0) == int(row["set_index"])),
            None,
        )
        if existing is not None:
            row["existing"] = {
                "load_kg": existing.get("load_kg"),
                "reps": existing.get("reps"),
                "rir": existing.get("rir"),
                "velocity": existing.get("velocity"),
            }
            row["conflicts"] = {
                key: [row[key], existing.get(key)]
                for key in ("load_kg", "reps", "rir")
                if row.get(key) != existing.get(key)
            }
    if not apply:
        return {"preview": parsed, "workout": workout}
    if parsed["errors"]:
        raise ValueError("import has errors; preview and fix them first")
    # The plan is frozen at start, so a file exercise that is not on it becomes extra work:
    # the sets are imported with no plan attribution instead of extending the prescription
    # (DEC-RESOLVER-23). The preview's `plan_new` flag labels those rows for the client.
    with db.transaction(conn):
        batch_id = uuid.uuid4().hex
        undo: list[dict] = []
        for row in parsed["rows"]:
            base = conn.execute(
                "SELECT set_id FROM workout_set WHERE workout_id = ? AND exercise_id = ? "
                "AND set_index = ?",
                (workout_id, row["exercise_id"], row["set_index"]),
            ).fetchone()
            payload = {
                "load_kg": row["load_kg"], "reps": row["reps"], "rir": row["rir"],
                "velocity": row["velocity_mps"], "source": "import",
            }
            target_set_id: int
            if base is None:
                after = add_set(
                    conn, workout_id,
                    exercise_id=row["exercise_id"],
                    load_kg=row["load_kg"],
                    reps=row["reps"],
                    rir=row["rir"],
                    velocity=row["velocity_mps"],
                    source="import",
                    set_index=row["set_index"],
                )
                created = next(
                    item for item in after["sets"]
                    if item.get("exercise_id") == row["exercise_id"]
                    and int(item.get("set_index") or 0) == int(row["set_index"])
                )
                target_set_id = int(created["set_id"])
                undo.append({"action": "remove", "set_id": target_set_id})
            else:
                # The base row is immutable; restore if removed, then append the corrected
                # values.
                current = next(
                    (item for item in _sets(conn, workout_id)
                     if int(item["set_id"]) == int(base["set_id"])),
                    None,
                )
                if current is None:
                    _event(conn, workout_id, "restore_set", {},
                           target_set_id=int(base["set_id"]))
                before = {
                    key: (current or {}).get(key)
                    for key in ("load_kg", "reps", "rir", "velocity", "source")
                }
                target_set_id = int(base["set_id"])
                undo.append({"action": "update", "set_id": target_set_id,
                             "before": before})
                _event(conn, workout_id, "update_set", payload,
                       target_set_id=target_set_id)
            if row.get("rep_velocities"):
                prior = _append_reps(
                    conn, workout_id, target_set_id, row["rep_velocities"],
                    source="import", batch_id=batch_id,
                )
                undo.append({
                    "action": "reps", "set_id": target_set_id,
                    "before": (prior or {}).get("reps") or [],
                })
        _event(conn, workout_id, "import_applied",
               {"batch_id": batch_id, "undo": undo})
        return {"preview": parsed, "workout": get(conn, workout_id)}


def undo_import(conn, workout_id: str) -> dict:
    """Undo the latest import batch, without deleting its audit events."""
    # Symmetric with import_csv(apply=True): only an in-progress workout may change. Undoing
    # on a completed workout would diverge the draft events from the materialised clean_set
    # rows, which no later step reconciles.
    with db.transaction(conn):
        workout = get(conn, workout_id)
        if workout is None:
            raise ValueError("workout not found")
        if workout["status"] != "in_progress":
            raise ValueError("workout is not in progress")
        row = conn.execute(
            "SELECT event_id, payload_json FROM workout_event WHERE workout_id = ? "
            "AND event_type = 'import_applied' ORDER BY event_id DESC LIMIT 1",
            (workout_id,),
        ).fetchone()
        if row is None:
            raise ValueError("no import to undo")
        payload = json.loads(row["payload_json"] or "{}")
        undone = conn.execute(
            "SELECT 1 FROM workout_event WHERE workout_id = ? AND event_type = 'import_undone' "
            "AND json_extract(payload_json, '$.batch_id') = ? LIMIT 1",
            (workout_id, payload.get("batch_id")),
        ).fetchone()
        if undone is not None:
            raise ValueError("latest import is already undone")
        for item in reversed(payload.get("undo", [])):
            if item.get("action") == "remove":
                _event(conn, workout_id, "remove_set", {"set_id": item["set_id"]},
                       target_set_id=int(item["set_id"]))
            elif item.get("action") == "update":
                _event(conn, workout_id, "update_set", item.get("before") or {},
                       target_set_id=int(item["set_id"]))
            elif item.get("action") == "reps":
                _append_reps(
                    conn, workout_id, int(item["set_id"]), item.get("before") or [],
                    source="import", batch_id=payload.get("batch_id"),
                )
        _event(conn, workout_id, "import_undone", {"batch_id": payload.get("batch_id")})
        return _get_required(conn, workout_id)


def _comparison(workout: Mapping[str, Any], *, original: bool = False) -> dict:
    """Compare actual sets with the frozen plan using stored plan-item identity.

    Display contract only. This is the comparison available before a workout is materialised
    (in progress or abandoned), so `/api/workout/<id>` keeps it. It is not a metric source:
    completed workouts use `adherence.analyse` (DEC-AFC-01).

    The exercise name is never used as the join key. A set written before the item index was
    stored, or one whose index points at a different exercise, remains unmatched and is
    visible in ``extra`` instead of being guessed into the first same-name item.
    """
    items = list((workout.get("plan") or {}).get("items") or [])
    actual = list(workout.get("sets") or [])
    plan_modified = bool(workout.get("plan_modified"))
    duplicate_exercises = {
        str(item.get("exercise_id")) for item in items
        if sum(1 for other in items if other.get("exercise_id") == item.get("exercise_id")) > 1
    }
    rows = []
    assigned: set[int] = set()
    for index, item in enumerate(items):
        identity = _item_identity(item, index)
        planned_sets = int(item.get("sets") or 0)
        matching = [
            row for row in actual
            if _row_plan_identity(workout, row) == identity
            and str(row.get("exercise_id")) == str(item.get("exercise_id"))
        ]
        mismatched = [
            row for row in actual
            if row.get("prescription_item_index") is not None
            and int(row.get("prescription_item_index")) == identity
            and str(row.get("exercise_id")) != str(item.get("exercise_id"))
        ]
        assigned.update(int(row["set_id"]) for row in matching)
        match_status = (
            "unavailable" if mismatched or (original and plan_modified) else "matched"
        )
        count = len(matching)
        if match_status != "matched":
            status = "unavailable"
        elif count == 0:
            status = "missing"
        elif count < planned_sets:
            status = "under"
        elif count == planned_sets:
            status = "complete"
        else:
            status = "over"
        rows.append({
            "index": index,
            "display_index": index,
            "plan_item_index": identity,
            "item_id": identity,
            "exercise_id": item.get("exercise_id"),
            "match_status": match_status,
            "status": status,
            "planned_sets": planned_sets,
            "actual_sets": count,
            "actual_set_ids": [row.get("set_id") for row in matching],
            "planned_reps": [item.get("reps_low"), item.get("reps_high")],
            "actual_reps": [row.get("reps") for row in matching],
            "planned_load_kg": item.get("load_kg"),
            "actual_load_kg": [row.get("load_kg") for row in matching],
            "planned_rir": item.get("rir_target"),
            "actual_rir": [row.get("rir") for row in matching],
        })
    extra = []
    for row in actual:
        if int(row["set_id"]) in assigned:
            continue
        item_index = row.get("prescription_item_index")
        match_status = "unavailable"
        if item_index is None:
            match_status = (
                "ambiguous" if str(row.get("exercise_id")) in duplicate_exercises
                else "unavailable"
            )
        elif _row_plan_identity(workout, row) is None:
            match_status = "stale_index"
        extra.append({**row, "match_status": match_status})
    return {"items": rows, "extra": extra}


def _materialise(conn, workout: Mapping[str, Any], *, ended: str, duration: float,
                 duration_source: str, session_rpe: float | None,
                 session_rpe_recorded: bool, notes: str | None,
                 productivity: int | None = None) -> None:
    """Write the completed workout into session/clean_set once.

    The workout is the draft; the normal session is the durable record that reports and
    review already understand. Refuses to duplicate if completion is retried.
    """
    workout_id = str(workout["workout_id"])
    existing = conn.execute(
        "SELECT session_id FROM session WHERE session_id = ?", (workout_id,)
    ).fetchone()
    if existing is not None:
        return
    sets = _sets(conn, workout_id)
    entities = exercises.taxonomy().entities
    # Main lifts are what was performed, not every item that appeared in the plan.
    main_lifts = []
    for row in sets:
        exercise_id = str(row["exercise_id"])
        if exercise_id not in main_lifts and entities.get(exercise_id, {}).get("main_lift"):
            main_lifts.append(exercise_id)
    comparison = workout.get("comparison") or {}
    incomplete = any(
        item.get("status") in {"missing", "under"}
        for item in (comparison.get("items") or [])
    )
    # A manually recovered session is real training with no prescription claim: the
    # materialised row names its provenance in source and flags so history shows why
    # adherence is unavailable, while volume/e1RM/fatigue read it like any session.
    manual_recovery = workout.get("provenance") == "manual_recovery"
    flags = ["incomplete"] if incomplete else []
    if manual_recovery:
        flags.append("manual_recovery")
    working = [row for row in sets if row.get("rir") != 6]
    bodyweight_kg = (workout.get("readiness") or {}).get("bodyweight_kg")
    tonnage = 0.0
    tonnage_present = False
    for row in working:
        load = row.get("load_kg")
        reps = row.get("reps")
        props = entities.get(str(row["exercise_id"]), {})
        resolved = load_mod.resolve_load_basis(
            None if load is None else float(load),
            bodyweight_kg=(None if bodyweight_kg in (None, "") else float(bodyweight_kg)),
            is_bodyweight_type=bool(props.get("bodyweight_type", False)),
            is_time_based=bool(props.get("time_based", False)),
        )
        if resolved.external_load_kg is not None and reps is not None:
            tonnage += float(resolved.external_load_kg) * int(reps)
            tonnage_present = True
    conn.execute(
        """
        INSERT INTO session
            (session_id, occurred_on, workout_label, set_count, working_set_count,
             exercise_count, main_lifts, session_type,
             tonnage_kg, duration_min, duration_basis, flags, prescription_id, source,
             workout_id, session_rpe, session_rpe_recorded)
        VALUES (?, ?, 'workout mode', ?, ?, ?, ?, ?,
                ?, ?, 'measured', ?, ?, ?, ?, ?, ?)
        """,
        (
            workout_id, workout["for_date"], len(sets), len(working),
            len({row["exercise_id"] for row in sets}), json.dumps(main_lifts),
            workout["session_type"], tonnage if tonnage_present else None, duration,
            json.dumps(flags), workout.get("prescription_id"),
            "manual_recovery" if manual_recovery else "workout",
            workout_id, session_rpe,
            1 if session_rpe_recorded else 0,
        ),
    )
    for form in _form_ratings(conn, workout_id):
        conn.execute(
            "INSERT INTO session_form_rating (session_id, exercise_id, rating, note) "
            "VALUES (?, ?, ?, ?)",
            (workout_id, str(form["exercise_id"]), int(form["rating"]), form.get("note")),
        )
    import hashlib
    file_sha = "workout:" + hashlib.sha256(workout_id.encode("utf-8")).hexdigest()
    rep_state = _current_reps(conn, workout_id)
    for row in sets:
        _materialise_set(
            conn,
            workout=workout,
            row=row,
            entities=entities,
            bodyweight_kg=bodyweight_kg,
            file_sha=file_sha,
            rep_detail=rep_state.get(int(row["set_id"])),
        )
    if session_rpe is not None or notes or productivity is not None:
        repositories.append_session_feedback(
            conn, session_id=workout_id, srpe=session_rpe,
            duration_min=duration if duration > 0 else None,
            productivity=productivity, note=notes,
        )


def _materialise_set(
    conn,
    *,
    workout: Mapping[str, Any],
    row: Mapping[str, Any],
    entities: Mapping[str, Any],
    bodyweight_kg,
    file_sha: str,
    rep_detail: Mapping[str, Any] | None,
    supersedes_id: int | None = None,
    voided: bool = False,
    source_row_id: int | None = None,
) -> None:
    """Write one performed set into raw_row/clean_set/clean_rep.

    Used by completion and by late reconciliation, so a set that arrives after the session was
    completed lands in exactly the same shape as one that was present at completion.
    """
    workout_id = str(workout["workout_id"])
    exercise_id = str(row["exercise_id"])
    props = entities.get(exercise_id, {})
    bodyweight = bool(props.get("bodyweight_type"))
    load = row.get("load_kg")
    resolved = load_mod.resolve_load_basis(
        None if load is None else float(load),
        bodyweight_kg=(None if bodyweight_kg in (None, "") else float(bodyweight_kg)),
        is_bodyweight_type=bodyweight,
        is_time_based=bool(props.get("time_based", False)),
    )
    load_basis = resolved.basis
    external = resolved.external_load_kg
    reps_unit = "seconds" if props.get("time_based") else "reps"
    is_working = 0 if row.get("rir") == 6 else 1
    row_flags = [] if load_basis != "unknown" else ["LOAD_BASIS_UNKNOWN"]
    payload = json.dumps(dict(row), separators=(",", ":"))
    cursor = conn.execute(
        "INSERT INTO raw_row (table_name, source_row, file_sha256, payload) "
        "VALUES ('training', ?, ?, ?)",
        (int(source_row_id if source_row_id is not None else row["set_id"]),
         file_sha, payload),
    )
    raw_id = int(cursor.lastrowid)
    clean_cursor = conn.execute(
        """
        INSERT INTO clean_set
            (raw_id, session_id, occurred_on, exercise_id, raw_exercise, load_kg,
             load_basis, external_load_kg, reps, reps_unit, rir, rir_source,
             velocity_mps, velocity_present, tonnage_kg, is_working_set, flags,
             prescription_item_index, set_role, substitutes_plan_item_index,
             supersedes_id, voided)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            raw_id, workout_id, workout["for_date"], exercise_id, exercise_id,
            load, load_basis, external, row.get("reps"), reps_unit, row.get("rir"),
            ("logged_warmup" if row.get("rir") == 6 else "logged")
            if row.get("rir") is not None else "missing", row.get("velocity"),
            1 if row.get("velocity") is not None else 0,
            (float(external) * int(row["reps"]))
            if external is not None and row.get("reps") is not None else None,
            is_working, json.dumps(row_flags), row.get("prescription_item_index"),
            row.get("set_role"), row.get("substitutes_plan_item_index"),
            supersedes_id, 1 if voided else 0,
        ),
    )
    for rep in (rep_detail or {}).get("reps") or []:
        conn.execute(
            "INSERT INTO clean_rep (clean_set_id, rep_index, velocity_mps, source) "
            "VALUES (?, ?, ?, ?)",
            (int(clean_cursor.lastrowid), int(rep["rep_index"]),
             float(rep["velocity_mps"]), str((rep_detail or {}).get("source") or "import")),
        )


def _refresh_session_aggregates(conn, workout_id: str) -> None:
    """Recompute the durable session totals after a late set lands.

    The session row is what reports read, so a late set that only reached clean_set would be
    invisible. Plan-completeness flags are deliberately not recomputed: a session recorded as
    incomplete stays incomplete, which is the conservative direction (D8).
    """
    # Only live rows count: a superseded row and a removal tombstone are both excluded, which is
    # the same predicate the history views use.
    live = (
        "FROM clean_set s WHERE s.session_id = ? AND s.voided = 0 AND NOT EXISTS "
        "(SELECT 1 FROM clean_set child WHERE child.supersedes_id = s.set_id)"
    )
    totals = conn.execute(
        "SELECT COUNT(*) AS n, COALESCE(SUM(s.is_working_set), 0) AS w, "
        "       COUNT(DISTINCT s.exercise_id) AS e, SUM(s.tonnage_kg) AS t " + live,
        (workout_id,),
    ).fetchone()
    entities = exercises.taxonomy().entities
    performed = [
        str(row["exercise_id"]) for row in conn.execute(
            "SELECT DISTINCT s.exercise_id " + live, (workout_id,),
        )
    ]
    main_lifts = [
        exercise_id for exercise_id in performed
        if entities.get(exercise_id, {}).get("main_lift")
    ]
    conn.execute(
        "UPDATE session SET set_count = ?, working_set_count = ?, exercise_count = ?, "
        "       main_lifts = ?, tonnage_kg = ? WHERE session_id = ?",
        (
            int(totals["n"]), int(totals["w"]), int(totals["e"]),
            json.dumps(main_lifts), totals["t"], workout_id,
        ),
    )


def _record_late_finish(
    conn, workout_id: str, ended_at: dt.datetime, device_id: str | None
) -> None:
    """Preserve an earlier finish instant without rewriting the recorded completion."""
    stamp = ended_at.astimezone(dt.UTC).isoformat(timespec="seconds")
    existing = conn.execute(
        "SELECT payload_json FROM workout_event WHERE workout_id = ? "
        "AND event_type = 'late_finish' ORDER BY event_id DESC LIMIT 1",
        (workout_id,),
    ).fetchone()
    if existing is not None:
        try:
            if json.loads(existing["payload_json"] or "{}").get("ended_at") == stamp:
                return
        except ValueError:
            pass
    _event(conn, workout_id, "late_finish",
           {"ended_at": stamp, "device_id": device_id})


def _late_window(conn, workout: Mapping[str, Any], late: bool, payload: dict) -> bool:
    """Whether this write applies to a completed session; raises when it may not.

    One rule for every late-capable event: in-progress is normal, completed is late only inside
    an open window, a completed session with no window is an ordinary refusal and must leave no
    audit noise, and a closed window preserves the payload before refusing (D8).
    """
    if workout["status"] == "in_progress":
        return False
    if not late or workout["status"] != "completed":
        raise ValueError("workout is not in progress")
    window = reconciliation.state(conn, str(workout["workout_id"]))["state"]
    if window == "none":
        raise ValueError("workout is not in progress")
    if window != "open":
        raise reconciliation.WindowClosed(
            "the reconciliation window for this workout has closed", payload
        )
    return True


def _clean_set_id_for(conn, workout_id: str, set_id: int) -> int | None:
    row = conn.execute(
        "SELECT cs.set_id FROM clean_set cs "
        "JOIN raw_row rr ON rr.raw_id = cs.raw_id "
        "WHERE cs.session_id = ? AND rr.source_row = ? AND rr.table_name = 'training' "
        "ORDER BY cs.set_id DESC LIMIT 1",
        (workout_id, int(set_id)),
    ).fetchone()
    return int(row["set_id"]) if row is not None else None


def _repair_late_set(conn, workout_id: str, set_id: int, *, removed: bool = False) -> None:
    """Re-derive one materialised set after a late correction or removal.

    clean_set is append-only, like the rest of the history: a correction appends a successor that
    supersedes the old row, and a removal appends a tombstone that supersedes it and is itself
    voided. Readers exclude both, which is the same mechanism a history edit already uses.
    """
    old_id = _clean_set_id_for(conn, workout_id, set_id)
    workout = get(conn, workout_id)
    if workout is None:
        return
    current = next(
        (row for row in _sets(conn, workout_id) if int(row["set_id"]) == int(set_id)),
        None,
    )
    if old_id is None:
        if current is not None and not removed:
            _materialise_late_set(conn, workout, current)
        _refresh_session_aggregates(conn, workout_id)
        return
    if removed or current is None:
        old = conn.execute(
            "SELECT * FROM clean_set WHERE set_id = ?", (old_id,)
        ).fetchone()
        if old is not None:
            _materialise_set(
                conn,
                workout=workout,
                row={
                    "set_id": int(set_id),
                    "exercise_id": old["exercise_id"],
                    "load_kg": old["load_kg"],
                    "reps": old["reps"],
                    "rir": old["rir"],
                    "velocity": old["velocity_mps"],
                    "prescription_item_index": old["prescription_item_index"],
                    "set_role": old["set_role"],
                    "substitutes_plan_item_index": old["substitutes_plan_item_index"],
                },
                entities=exercises.taxonomy().entities,
                bodyweight_kg=(workout.get("readiness") or {}).get("bodyweight_kg"),
                # A repair is its own provenance batch, so raw_row's uniqueness key
                # (table, source row, file) does not collide with the original import.
                file_sha="late:" + uuid.uuid4().hex,
                rep_detail=None,
                supersedes_id=old_id,
                voided=True,
                source_row_id=int(set_id),
            )
    else:
        _materialise_set(
            conn,
            workout=workout,
            row=current,
            entities=exercises.taxonomy().entities,
            bodyweight_kg=(workout.get("readiness") or {}).get("bodyweight_kg"),
            file_sha="late:" + uuid.uuid4().hex,
            rep_detail=_current_reps(conn, workout_id).get(int(set_id)),
            supersedes_id=old_id,
            voided=False,
            source_row_id=int(set_id),
        )
    _refresh_session_aggregates(conn, workout_id)


def _materialise_late_set(conn, workout: Mapping[str, Any], row: Mapping[str, Any]) -> None:
    """Apply one late set to the durable record and refresh the session totals."""
    import hashlib

    workout_id = str(workout["workout_id"])
    _materialise_set(
        conn,
        workout=workout,
        row=row,
        entities=exercises.taxonomy().entities,
        bodyweight_kg=(workout.get("readiness") or {}).get("bodyweight_kg"),
        file_sha="workout:" + hashlib.sha256(workout_id.encode("utf-8")).hexdigest(),
        rep_detail=_current_reps(conn, workout_id).get(int(row["set_id"])),
    )
    _refresh_session_aggregates(conn, workout_id)


def end(
    conn,
    workout_id: str,
    *,
    session_rpe: float | None,
    not_recorded: bool = False,
    duration_min: float | None = None,
    productivity: int | None = None,
    notes: str | None = None,
    ended_at: str | None = None,
    pending_devices: list[str] | None = None,
    device_id: str | None = None,
    ended_future_tolerance_minutes: float = 1,
) -> dict:
    workout = get(conn, workout_id)
    if workout is None:
        raise ValueError("workout not found")
    if workout["status"] == "completed":
        # A lost response to a successful end, or a phone-held finish that arrives after another
        # device completed the session, must not look like a failure. The completion is not
        # repeated; pending devices can still open the reconciliation window, an earlier finish
        # instant is preserved, and completion feedback the first finish left blank is filled.
        with db.transaction(conn):
            current = get(conn, workout_id)
            if current is None:
                raise ValueError("workout not found")
            if current["status"] != "completed":
                raise ValueError("workout is not completed")
            _finish_already_completed(
                conn, current, session_rpe=session_rpe, not_recorded=not_recorded,
                productivity=productivity, notes=notes, ended_at=ended_at,
                pending_devices=pending_devices, device_id=device_id,
            )
        return _get_required(conn, workout_id)
    if workout["status"] != "in_progress":
        raise ValueError("workout is not in progress")
    start = _parse(workout.get("started_at"))
    ended_dt = _parse(ended_at) if ended_at is not None else dt.datetime.now(dt.UTC)
    if ended_at is not None and ended_dt is None:
        raise ValueError("ended_at must be an ISO-8601 timestamp")
    if ended_dt is not None:
        if start is not None and ended_dt < start:
            raise ValueError("ended_at must not be before the workout start")
        if ended_dt > dt.datetime.now(dt.UTC) + dt.timedelta(
            minutes=ended_future_tolerance_minutes
        ):
            raise ValueError("ended_at must not be in the future")
    measured_seconds = (
        max(0, int((ended_dt - start).total_seconds()))
        if start is not None and ended_dt is not None else _elapsed(workout)
    )
    if duration_min is not None:
        duration = float(duration_min)
        if duration <= 0:
            raise ValueError("duration_min must be positive")
        source = "manual"
    else:
        duration = measured_seconds / 60.0
        source = "measured"
    if session_rpe is not None:
        rpe = float(session_rpe)
        if not 1 <= rpe <= 10:
            raise ValueError("session_rpe must be between 1 and 10")
    elif not_recorded:
        rpe = None
    else:
        raise ValueError("session_rpe is required, or mark it not recorded")
    ended = (ended_dt.astimezone(dt.UTC).isoformat(timespec="seconds")
             if ended_dt is not None else _now())
    with db.transaction(conn):
        # Re-read under the write lock. Two concurrent completion requests can both observe
        # in_progress in the read above, so this is the authoritative check: BEGIN IMMEDIATE
        # serialises them and the loser sees 'completed' here instead of repeating the
        # materialisation, dwell advance, status transition, analytics revision and end event.
        current = get(conn, workout_id)
        if current is None:
            raise ValueError("workout not found")
        if current["status"] == "completed":
            # The concurrent finisher lost the race, but its finish can still carry pending
            # device information, an earlier instant or feedback the winner left blank.
            _finish_already_completed(
                conn, current, session_rpe=session_rpe, not_recorded=not_recorded,
                productivity=productivity, notes=notes, ended_at=ended_at,
                pending_devices=pending_devices, device_id=device_id,
            )
        else:
            if current["status"] != "in_progress":
                raise ValueError("workout is not in progress")
            _complete(conn, current, ended=ended, duration=duration, source=source,
                      measured_seconds=measured_seconds, rpe=rpe, not_recorded=not_recorded,
                      notes=notes, productivity=productivity)
            if pending_devices:
                reconciliation.open_window(
                    conn, workout_id,
                    pending_devices=list(pending_devices),
                )
    return _get_required(conn, workout_id)


def _finish_already_completed(
    conn,
    workout: Mapping[str, Any],
    *,
    session_rpe: float | None,
    not_recorded: bool,
    productivity: int | None,
    notes: str | None,
    ended_at: str | None,
    pending_devices: list[str] | None,
    device_id: str | None,
) -> None:
    """Apply the late parts of a finish to a session another request already completed.

    The completion, materialisation and ``end`` event stand. Pending devices still open the
    reconciliation window, an earlier finish instant is preserved as ``late_finish`` (ended_at
    is never rewritten), and feedback the first finish left unrecorded is appended. Existing
    feedback is never overwritten: a later finish fills gaps only.
    """
    workout_id = str(workout["workout_id"])
    if pending_devices:
        reconciliation.open_window(
            conn, workout_id,
            pending_devices=list(pending_devices),
        )
    recorded = _parse(workout.get("ended_at"))
    supplied = _parse(ended_at) if ended_at is not None else None
    if supplied is not None and recorded is not None and supplied < recorded:
        _record_late_finish(conn, workout_id, supplied, device_id)

    merged = session_feedback_feature.merged(conn, workout_id) or {}
    fill: dict[str, Any] = {}
    if (session_rpe is not None and not not_recorded
            and merged.get("srpe") is None
            and not int(workout.get("session_rpe_recorded") or 0)):
        fill["srpe"] = float(session_rpe)
    if productivity is not None and merged.get("productivity") is None:
        fill["productivity"] = int(productivity)
    if ((notes or "").strip() and merged.get("note") is None
            and not str(workout.get("notes") or "").strip()):
        fill["note"] = str(notes).strip()
    if not fill:
        return
    repositories.append_session_feedback(
        conn,
        session_id=workout_id,
        srpe=fill.get("srpe"),
        productivity=fill.get("productivity"),
        note=fill.get("note"),
    )
    if "srpe" in fill:
        conn.execute(
            "UPDATE workout_session SET session_rpe = ?, session_rpe_recorded = 1 "
            "WHERE workout_id = ?",
            (fill["srpe"], workout_id),
        )
        conn.execute(
            "UPDATE session SET session_rpe = ?, session_rpe_recorded = 1 "
            "WHERE session_id = ?",
            (fill["srpe"], workout_id),
        )
    if "note" in fill:
        conn.execute(
            "UPDATE workout_session SET notes = ? WHERE workout_id = ?",
            (fill["note"], workout_id),
        )


def _complete(conn, workout: Mapping[str, Any], *, ended: str, duration: float,
              source: str, measured_seconds: int, rpe: float | None,
              not_recorded: bool, notes: str | None,
              productivity: int | None) -> None:
    """Run the completion side effects once, inside the caller's write transaction."""
    workout_id = str(workout["workout_id"])
    _materialise(
        conn, workout, ended=ended, duration=duration, duration_source=source,
        session_rpe=rpe, session_rpe_recorded=not not_recorded, notes=notes,
        productivity=productivity,
    )
    # The dwell counter advances with the durable clean_set rows the materialise step just wrote,
    # once per exercise per training day. See docs/technical/methodology/DWELL-AND-ROTATION.md.
    profile = settings_profile.latest(conn, str(workout["for_date"]))
    resolved = settings_profile.resolved_registry(
        profile["overrides"] if profile else {}
    )
    dwell_feature.record_completion(
        conn,
        session_id=workout_id,
        for_date=str(workout["for_date"]),
        target=int(resolved["resolver.dwell.target"]),
    )
    # No critique is computed at completion: the rubric is a retired diagnostic
    # (DEC-EVAL-09), and ending a workout must not depend on it.
    conn.execute(
        """
        UPDATE workout_session
        SET status = 'completed', ended_at = ?, duration_measured_s = ?,
            duration_min = ?, duration_source = ?, session_rpe = ?,
            session_rpe_recorded = ?, notes = COALESCE(?, notes)
        WHERE workout_id = ?
        """,
        (ended, measured_seconds, duration, source, rpe,
         0 if not_recorded else 1, notes, workout_id),
    )
    derived_was_ready = derived_core.is_ready(conn, derived_core.spec())
    analytics_revision.record_mutation(
        conn, "workout_end", session_id=workout_id,
        detail={"workout_id": workout_id},
    )
    derived_core.refresh_sessions(
        conn, [workout_id], was_ready=derived_was_ready
    )
    _event(conn, workout_id, "end", {"duration_min": duration,
                                     "session_rpe": rpe,
                                     "not_recorded": bool(not_recorded),
                                     "productivity": productivity})


def abandon_stale(conn, before_iso: str) -> int:
    """Lazily abandon in-progress sessions whose last activity predates the cutoff."""
    rows = conn.execute(
        "SELECT workout_id FROM workout_session "
        "WHERE status = 'in_progress' "
        "  AND COALESCE(last_activity_at, started_at) < ?",
        (str(before_iso),),
    ).fetchall()
    count = 0
    with db.transaction(conn):
        for row in rows:
            abandon(conn, row["workout_id"], reason="idle")
            count += 1
    return count


def abandon(conn, workout_id: str, *, reason: str | None = None) -> dict:
    workout = get(conn, workout_id)
    if workout is None:
        raise ValueError("workout not found")
    if workout["status"] != "in_progress":
        raise ValueError("workout is not in progress")
    cursor = conn.execute(
        "UPDATE workout_session SET status = 'abandoned', ended_at = ?, "
        "duration_measured_s = ? WHERE workout_id = ? AND status = 'in_progress'",
        (_now(), _elapsed(workout), workout_id),
    )
    if cursor.rowcount == 0:
        # A concurrent finish/abandon won between the status check above and this update;
        # never overwrite a completed workout with abandoned.
        raise ValueError("workout is not in progress")
    _event(conn, workout_id, "abandon", {"reason": reason} if reason else {})
    return _get_required(conn, workout_id)

"""Queueing iOS plan requests: the one path the phone and pre-generation share.

``POST /api/ios/v1/prescriptions`` and the daily 02:00 pre-generation both queue through
:func:`queue_plan_request`, so the server-owned defaults, the illness / scheduled-deload /
drop confirmation gates and the build-input freezing can never drift between them
(strength-app#5). Pre-generation is an internal operation: it never fabricates HTTP auth,
it answers no confirmation on the athlete's behalf, and it only ensures a plan exists —
a valid live plan is kept exactly as it is.
"""

from __future__ import annotations

import datetime
import uuid
from typing import Any

from strength_coach import ios_config, plan_validity, settings_profile
from strength_coach.features import breaks as breaks_feature
from strength_coach.features import deload as deload_feature
from strength_coach.features import illness as illness_feature
from strength_coach.features import injury_signal
from strength_coach.prescribe import rust_deload
from strength_coach.prescribe import volume_budget as volume_budget_mod
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.store import db, ios_workflow, queries


def default_settings() -> dict[str, Any]:
    """The server-owned request defaults when the phone sends no settings.

    This is the single definition: the prescriptions handler returns it for an absent
    ``settings`` object and pre-generation queues with it, so the 02:00 plan is the plan
    the app would have asked for.
    """
    return {"session_type": "auto", "minimum_session": False}


def drop_confirmation_window(conn, day: str) -> dict:
    """The single server-side answer for whether the drop confirmation applies."""
    profile = dict(queries.athlete_profile(conn, as_of=day) or {})
    cfg = volume_budget_mod.BudgetConfig.load(conn=conn, on_date=day)
    active = volume_budget_mod.drop_mode_active(profile, cfg)
    window = volume_budget_mod.drop_competition_window(
        profile, day, cfg.drop_competition_confirm_days
    )
    rust = ResolverSettings.load(conn, day).rust_enabled
    applies = bool(active and window["in_window"] and not rust)
    reason = (
        "confirmation required" if applies
        else "the weekly volume drop is not applied with the Rust resolver" if rust
        else "drop mode is not active" if not active
        else window["reason"]
    )
    return {
        "date": day,
        "applies": applies,
        "drop_mode_active": active,
        "in_window": window["in_window"],
        "days_until": window["days_until"],
        "window_days": window["window_days"],
        "competition_date": window["competition_date"],
        "reason": reason,
    }


def _scheduled_decision_snapshot(
    conn, scheduled, decision_request, operation_id: str, issued_plan_id: str,
):
    """Record an owner's scheduled-deload decision and freeze what the build must see.

    A decision is recorded once, keyed by the operation and issuance, and the snapshot
    keeps the resulting owner decision even if the event changes later. With no decision
    the current event state is frozen instead, so the background build cannot observe a
    later edit.
    """
    if scheduled is not None and decision_request is not None:
        try:
            decision_id = deload_feature.record_scheduled_decision(
                conn,
                event=scheduled,
                decision=decision_request.get("decision"),
                expected_decision_id=decision_request.get("expected_decision_id"),
                operation_id=operation_id,
                issuance_id=issued_plan_id,
                decided_at=ios_workflow.iso(ios_workflow.now()),
            )
        except deload_feature.ScheduledDeloadDecisionError as exc:
            raise ios_workflow.IOSWorkflowError(
                exc.status, exc.code, str(exc)
            ) from exc
        selected_decision = str(decision_request.get("decision") or "")
        owner_decision = {
            "accept": "accepted",
            "defer": "deferred",
            "dismiss": "dismissed",
        }.get(selected_decision)
        return {
            "reason": scheduled.reason,
            "trigger": scheduled.trigger,
            "block_week": scheduled.block_week,
            "event_id": scheduled.event_id,
            "schedule_anchor": scheduled.schedule_anchor,
            "window_starts_on": scheduled.window_starts_on,
            "window_ends_on": scheduled.window_ends_on,
            "owner_decision": owner_decision,
            "owner_decision_id": decision_id,
        }
    if scheduled is not None:
        return {
            "reason": scheduled.reason,
            "trigger": scheduled.trigger,
            "block_week": scheduled.block_week,
            "event_id": scheduled.event_id,
            "schedule_anchor": scheduled.schedule_anchor,
            "window_starts_on": scheduled.window_starts_on,
            "window_ends_on": scheduled.window_ends_on,
            "owner_decision": scheduled.owner_decision,
            "owner_decision_id": scheduled.owner_decision_id,
            "decision_label": deload_feature.owner_decision_label(
                scheduled.owner_decision
            ),
        }
    return None


def queue_plan_request(
    conn,
    *,
    device_id: str,
    pairing_device_id: str,
    config: ios_config.IOSConfig,
    today: str,
    settings: dict[str, Any] | None = None,
    confirmations: dict[str, Any] | None = None,
    illness_state: dict[str, Any] | None = None,
    recovery: bool = False,
    illness_ack: bool = False,
    decision_request: dict[str, Any] | None = None,
    operation_id: str | None = None,
    origin: str = "requested",
    now: datetime.datetime | None = None,
) -> dict[str, Any]:
    """Validate the confirmation gates and queue one plan request for ``today``.

    Raises ``IOSWorkflowError`` exactly as the prescriptions route always has:
    ``illness_decision_required`` while an episode is active with no athlete choice, and
    ``confirmation_required`` when a scheduled-deload or drop decision is pending. The
    caller decides what a refusal means — the route returns it, pre-generation skips.
    Nothing is queued when a gate refuses.
    """
    settings = dict(settings) if settings is not None else default_settings()
    confirmations = dict(confirmations or {})
    if illness_state is None:
        illness_state = illness_feature.state(conn, today)
    if illness_state["active"] and not (recovery or illness_ack):
        raise ios_workflow.IOSWorkflowError(
            409, "illness_decision_required",
            "an illness episode is active; choose a recovery session or confirm training",
            details={
                "illness": illness_state,
                "can_recover": True,
                "can_train": True,
            },
        )

    resolved = settings_profile.feature_settings(conn, today)
    issued_plan_id = uuid.uuid4().hex
    # This request is a new issuance, so a deferral from an earlier one asks again; the
    # deferring issuance itself already answered. Flag-on the core decides that, and the
    # event, from the same derivation the queued build runs (issue #126).
    deload_state = rust_deload.deload_state(
        conn, today, config=resolved.deload,
        injury_config=resolved.injury_config(injury_signal.InjuryConfig.load()),
        issuance_id=issued_plan_id,
    )
    scheduled = deload_state.scheduled
    pending: dict[str, Any] = {}
    if scheduled is None and decision_request is not None:
        raise ios_workflow.IOSWorkflowError(
            409, "deload_event_changed",
            "there is no scheduled deload event to decide",
        )
    if scheduled is not None and decision_request is not None \
            and scheduled.owner_decision in {"accepted", "dismissed"}:
        raise ios_workflow.IOSWorkflowError(
            409, "decision_already_final",
            "this scheduled deload already has a final decision",
        )
    if scheduled is not None and deload_state.suggestion is not None:
        if decision_request is None:
            # A reactive local deload is narrower, not stricter: it reduces one region's
            # lifts at the same depth while the scheduled decision reduces every item.
            # Suppressing the question here silently skipped the block's deload.
            pending["scheduled_deload"] = {
                "reason": deload_feature.suggestion_copy(
                    scheduled, deload_state.reactive, config=resolved.deload
                ),
                "event_id": scheduled.event_id,
                "decision_id": scheduled.owner_decision_id,
                "window_starts_on": scheduled.window_starts_on,
                "window_ends_on": scheduled.window_ends_on,
                "scheduled": True,
            }
        elif decision_request.get("event_id") != scheduled.event_id:
            raise ios_workflow.IOSWorkflowError(
                409, "deload_event_changed",
                "the scheduled deload event changed; refresh and try again",
                details={"event_id": scheduled.event_id},
            )
        elif decision_request.get("expected_decision_id") != scheduled.owner_decision_id:
            raise ios_workflow.IOSWorkflowError(
                409, "decision_changed",
                "the scheduled-deload decision changed; refresh and try again",
                details={"decision_id": scheduled.owner_decision_id},
            )
    drop_window = drop_confirmation_window(conn, today)
    if drop_window["applies"] and "drop" not in confirmations:
        pending["drop"] = drop_window
    if pending:
        raise ios_workflow.IOSWorkflowError(
            409, "confirmation_required",
            "a training decision needs confirmation",
            details=pending,
        )

    operation = operation_id or str(uuid.uuid4())
    scheduled_snapshot = _scheduled_decision_snapshot(
        conn, scheduled, decision_request, operation, issued_plan_id
    )
    # Freeze the raw schedule/ledger rows after any decision write, so
    # the queued build derives the deload from the state the owner
    # answered (issue #125) instead of a precomputed decision.
    profile = dict(queries.athlete_profile(conn, as_of=today) or {})
    frozen_schedule = deload_feature.schedule_rows(
        conn, today, profile.get("block_start_date")
    )

    created = now if now is not None else ios_workflow.now()
    if created.tzinfo is None:
        created = created.replace(tzinfo=datetime.UTC)
    created_iso = ios_workflow.iso(created)
    request_expires_at = ios_workflow.iso(
        created + datetime.timedelta(seconds=config.plan_request_ttl_seconds)
    )
    # The execution the athlete will start offline. Minted here, not at start, so both
    # devices can name it before either of them reaches the server (D1, WP0 section 5).
    execution_id = str(uuid.uuid4())
    ios_workflow.enqueue_plan_request(
        conn,
        issued_plan_id=issued_plan_id,
        execution_id=execution_id,
        device_id=device_id,
        pairing_device_id=pairing_device_id,
        for_date=today,
        requested_session_type=str(settings["session_type"]),
        settings=settings,
        build_inputs={
            "scheduled_deload": scheduled_snapshot,
            "deload_schedule": frozen_schedule,
            "drop_confirmed": confirmations.get("drop") is True,
            "illness_recovery": bool(recovery),
            "illness_started_on": illness_state.get("started_on"),
        },
        readiness_json="{}",
        created_at=created_iso,
        request_expires_at=request_expires_at,
        validity_fingerprint=plan_validity.fingerprint(conn, today),
        plan_origin=origin,
    )
    return {
        "issued_plan_id": issued_plan_id,
        "execution_id": execution_id,
        "status": "queued",
        "for_date": today,
        "request_expires_at": request_expires_at,
        "plan_expires_at": None,
        "settings": settings,
    }


def _live_plan_is_usable(conn, row, *, today: str, now_iso: str) -> bool:
    """True when the live row is a valid plan pre-generation must keep, not replace.

    Queued/building for today within its build deadline and ready within its start
    window both count, provided the validity fingerprint still matches. A ready plan
    for yesterday still inside its past-midnight hour is also kept: ensuring today's
    plan must never kill a plan the athlete can still start.
    """
    status = str(row["status"])
    if status in {"queued", "building"}:
        if str(row["for_date"]) != today:
            return False
        if str(row["request_expires_at"]) <= now_iso:
            return False
    elif status == "ready":
        expires = row["plan_expires_at"]
        if expires is None or str(expires) <= now_iso:
            return False
    else:
        return False
    return plan_validity.row_is_valid(conn, row)


def ensure_todays_plans(
    conn,
    *,
    now: datetime.datetime | None = None,
    config: ios_config.IOSConfig | None = None,
    for_date: str | None = None,
) -> list[dict[str, Any]]:
    """Ensure each active phone pairing has a valid plan for today (Europe/London).

    Idempotent: a valid live plan — including one the athlete requested before 02:00 —
    is kept and never duplicated or overwritten. A plan is queued only when none valid
    exists, through the same default request path the app uses; when today is inside an
    active declared break the pairing is skipped without queueing, and when illness, a
    scheduled deload or a drop confirmation needs the athlete's decision the pairing is
    skipped and the ordinary request flow presents the question. Missed-run catch-up is
    the same operation later in the day: it creates today's plan only while today is
    still the London date (the usable window), never for a past date.
    """
    instant = now if now is not None else ios_workflow.now()
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=datetime.UTC)
    today = plan_validity.london_today(instant).isoformat()
    target = for_date or today
    cfg = config if config is not None else ios_config.load_config()
    results: list[dict[str, Any]] = []
    for pairing in ios_workflow.active_phone_pairings(conn):
        result: dict[str, Any] = {"pairing_device_id": pairing, "for_date": target}
        if target != today:
            # Catch-up only ever ensures the current London date; a past date's window
            # has closed and a future date is tomorrow's 02:00 job.
            result.update(action="skipped", reason="window_closed")
            results.append(result)
            continue
        if not cfg.mutations_enabled:
            result.update(action="skipped", reason="mutations_disabled")
            results.append(result)
            continue
        if breaks_feature.active_on(conn, target):
            # Planned time off: do not generate a workout the athlete has declared away
            # from. An existing live plan is left untouched and an explicit request still
            # works; only the automatic 02:00 ensure is suppressed.
            result.update(action="skipped", reason="declared_break")
            results.append(result)
            continue
        now_iso = ios_workflow.iso(instant)
        ios_workflow.terminalise_stale(conn, now_iso)
        if ios_workflow.consumed_plan_for_date(conn, pairing, target):
            result.update(action="skipped", reason="already_started")
            results.append(result)
            continue
        current = ios_workflow.current_plan(conn, pairing)
        if current is not None and _live_plan_is_usable(
            conn, current, today=target, now_iso=now_iso
        ):
            result.update(
                action="kept", reason="valid_plan_exists",
                issued_plan_id=current["issued_plan_id"],
            )
            results.append(result)
            continue
        if current is not None:
            # Record why the old row stops being live (invalid inputs) before the new
            # request supersedes whatever remains; the row itself is never deleted.
            plan_validity.supersede_if_invalid(conn, current, at_iso=now_iso)
        try:
            with db.transaction(conn):
                # Re-check inside the write transaction so two concurrent ensures
                # cannot both queue: the second sees the first's live row and keeps it.
                current = ios_workflow.current_plan(conn, pairing)
                if current is not None and _live_plan_is_usable(
                    conn, current, today=target, now_iso=now_iso
                ):
                    result.update(
                        action="kept", reason="valid_plan_exists",
                        issued_plan_id=current["issued_plan_id"],
                    )
                else:
                    queued = queue_plan_request(
                        conn,
                        device_id=pairing,
                        pairing_device_id=pairing,
                        config=cfg,
                        today=target,
                        origin="pregenerated",
                        now=instant,
                    )
                    result.update(
                        action="created", reason="no_valid_plan",
                        issued_plan_id=queued["issued_plan_id"],
                    )
        except ios_workflow.IOSWorkflowError as exc:
            # A confirmation gate refused: never answer for the athlete. The pairing
            # keeps no plan and the normal request flow presents the decision.
            pending = sorted(exc.details) if exc.details else []
            result.update(
                action="skipped", reason=exc.code,
                pending=pending,
            )
        results.append(result)
    return results

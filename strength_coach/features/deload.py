"""Deload policy: scheduled low-volume weeks plus the existing reactive triggers.

The evidence for a fixed deload calendar is weak, so this is a configurable policy, not a
scientific claim. The scheduled trigger needs the declared block anchor; without it, only the
reactive triggers run. Application lives in `prescribe.deload` to keep this feature layer below
the prescription layer.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from strength_coach.domain.symptoms import flare_from
from strength_coach.features import breaks as breaks_feature
from strength_coach.features import injury_signal
from strength_coach.rules import (
    History,
    RuleContext,
    RuleDocumentError,
    UnresolvedReference,
    evaluate,
    load_document,
    registry,
)
from strength_coach.store import queries, repositories
from strength_coach.utils import config_io, exercises

#: Confidence labels that may narrow a local deload's scope. `possible` stays display-only: a
#: suspected lift is not enough to narrow a safety cut (DEC-PROGRAMME-15).
ATTRIBUTION_SCOPE_CONFIDENCES = frozenset({"likely", "strong"})

#: Regions that never narrow by attribution. The low back is owned by the whole-session back
#: response (MOD-BACK-001) and has no readiness ceiling, so it keeps the mapped scope.
ATTRIBUTION_SCOPE_EXCLUDED_REGIONS = frozenset({"low_back"})

LOCAL_SCOPE_VALUES = ("attributed", "mapped")

#: Sentinel for a decision recorded before any prescription was requested. The append-only
#: ledger needs a value in `consumed_by_issuance_id`, and inventing a real-looking issuance id
#: would be a worse lie than naming the state: a deferral taken from the standing card applies
#: to the next issuance, which consumes it by appending a second deferred row.
UNCONSUMED_ISSUANCE = "unissued"


#: Human labels for the diagnostics shown when an attribution was present but not used.
ATTRIBUTION_NOTE_LABELS = {
    "session_only": "lift not recorded",
    "low_confidence": "confidence below likely",
    "not_in_region_map": "outside the region map",
    "stale_evidence": "evidence stale",
    "low_back_excluded": "low back keeps the map",
}


class ScheduledDeloadDecisionError(ValueError):
    """A scheduled deload decision is missing required evidence or is invalid."""

    def __init__(self, message: str, *, code: str, status: int) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


def _local_scope(reactive: dict[str, Any]) -> str:
    """Read `reactive.local.scope`; reject anything but the two documented values."""
    raw = (reactive.get("local") or {}).get("scope", "attributed")
    value = str(raw).strip().lower()
    if value not in LOCAL_SCOPE_VALUES:
        raise ValueError(
            "reactive.local.scope must be 'attributed' or 'mapped'"
        )
    return value


@dataclass(frozen=True)
class DeloadConfig:
    """Rules and thresholds for scheduled and reactive deload decisions."""

    enabled: bool = True
    scheduled_enabled: bool = True
    every_weeks: int = 6
    anchor_required: bool = True
    reactive_enabled: bool = True
    reactive_weeks: int = 2
    reactive_flares: int = 2
    local_enabled: bool = True
    local_lookback_days: int = 21
    #: How a local deload picks its items: `attributed` narrows to the athlete's recorded lifts
    #: when usable, `mapped` keeps the region map (DEC-PROGRAMME-15).
    local_scope: str = "attributed"
    set_reduction: int = 1
    minimum_sets: int = 2
    include_essential: bool = True
    load_multiplier: float = 0.90
    rir_add: int = 1
    #: YAML `prescription.primary_rir_cap`; required, no code default
    #: (owner audit, issue #96): missing YAML fails fast.
    primary_rir_cap: int = field(kw_only=True)
    source_path: Path = Path()

    @classmethod
    def from_document(
        cls, raw: Mapping[str, Any] | None, *, source: Path | None = None,
    ) -> DeloadConfig:
        """Build from an already-parsed document.

        The core-boundary path uses this: the document is part of the input, so the engine never
        reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        raw = raw or {}
        scheduled = raw.get("scheduled") or {}
        reactive = raw.get("reactive") or {}
        prescription = raw.get("prescription") or {}
        local_scope = _local_scope(reactive)
        # YAML is authoritative for the prescription arithmetic (issue
        # #96): a document missing a prescription key fails fast
        # instead of silently defaulting the deload depth. There is
        # no empty-document exception and no code default for
        # `primary_rir_cap` anywhere.
        for key in (
            "set_reduction", "minimum_sets_per_item", "include_essential",
            "load_multiplier", "rir_add", "primary_rir_cap",
        ):
            if key not in prescription or prescription[key] is None:
                raise ValueError(
                    f"deload config missing required key: prescription.{key}"
                )
        return cls(
            enabled=bool(raw.get("enabled", True)),
            scheduled_enabled=bool(scheduled.get("enabled", True)),
            every_weeks=max(1, int(scheduled.get("every_weeks", 6))),
            anchor_required=bool(scheduled.get("anchor_required", True)),
            reactive_enabled=bool(reactive.get("enabled", True)),
            reactive_weeks=max(1, int(reactive.get("consecutive_weeks", 2))),
            reactive_flares=max(1, int(reactive.get("consecutive_flares", 2))),
            local_enabled=bool((reactive.get("local") or {}).get("enabled", True)),
            local_lookback_days=max(
                1, int((reactive.get("local") or {}).get("lookback_days", 21))
            ),
            local_scope=local_scope,
            set_reduction=max(0, int(prescription["set_reduction"])),
            minimum_sets=max(1, int(prescription["minimum_sets_per_item"])),
            include_essential=bool(prescription["include_essential"]),
            load_multiplier=float(prescription["load_multiplier"]),
            rir_add=max(0, int(prescription["rir_add"])),
            primary_rir_cap=max(0, int(prescription["primary_rir_cap"])),
            source_path=source or Path(),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> DeloadConfig:
        raw, source = config_io.load_yaml("deload", path)
        return cls.from_document(raw, source=source)


@dataclass(frozen=True)
class DeloadDecision:
    """Deload outcome with the evidence and rule references supporting it."""

    reason: str
    trigger: str
    block_week: int | None = None
    # Scope is explicit so the reducer never applies a full deload and then tries to undo it.
    # `full` reduces every item (scheduled deloads and the athlete's own choice). `local`
    # reduces the items the triggering regions load; `spinal_cost` reduces the lifts that
    # compose the weekly spinal cost. Automatic decisions are never full.
    scope: str = "full"
    regions: tuple[str, ...] = ()
    patterns: tuple[str, ...] = ()
    exercise_ids: tuple[str, ...] = ()
    #: How the scope was chosen for a local decision: `mapped`, `attributed`, or `mixed` when
    #: active regions used different sources. Full decisions keep the default.
    scope_source: str = "mapped"
    #: The usable attributed lifts that narrowed a local scope, with label and confidence.
    attribution: tuple[dict, ...] = ()
    evidence: tuple[dict, ...] = ()
    policy: str = ""
    event_id: str | None = None
    schedule_anchor: str | None = None
    window_starts_on: str | None = None
    window_ends_on: str | None = None
    owner_decision: str | None = None
    owner_decision_id: int | None = None
    owner_decided_on: str | None = None
    owner_reconsider_after: str | None = None

    def applies_to(self, exercise_id: str) -> bool:
        """Whether this decision may change one prescription item."""
        if self.scope == "full":
            return True
        return exercise_id in self.exercise_ids


@dataclass(frozen=True)
class ReactiveEvaluation:
    """Outcome of the two automatic triggers, including a failed spinal evaluation."""

    status: str
    reason: str | None = None
    trigger: str | None = None
    failures: tuple[dict[str, str], ...] = ()
    spinal: dict[str, Any] | None = None
    flares: dict[str, Any] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "trigger": self.trigger,
            "failures": list(self.failures),
            "spinal": self.spinal,
            "flares": self.flares,
        }


SPINAL_EVALUATION_ERRORS = (
    RuleDocumentError,
    UnresolvedReference,
    KeyError,
    ValueError,
    TypeError,
    OSError,
)

LOCAL_EVALUATION_ERRORS = (
    injury_signal.InjuryConfigError,
    KeyError,
    ValueError,
    TypeError,
    OSError,
)


OWNER_DECISION_LABELS = {
    None: "awaiting",
    "accepted": "accepted",
    "deferred": "deferred (asks again on the next issuance)",
    "dismissed": "dismissed",
}


def owner_decision_label(owner_decision: str | None) -> str:
    """One vocabulary for the CLI, the dashboard card and the contract (DEC-PROGRAMME-14).

    `awaiting` means no choice has been recorded. `deferred` states when the question
    returns, because that is the one label whose consequence is not obvious: the next
    issuance asks again, every time, with no expiry.
    """
    return OWNER_DECISION_LABELS.get(owner_decision, "awaiting")


def suggestion_copy(
    scheduled: DeloadDecision,
    local: DeloadDecision | None = None,
    *,
    config: DeloadConfig | None = None,
) -> str:
    """Copy for a due scheduled event, naming any local deload already in force.

    A scheduled decision is not an alternative to a reactive local one: the local decision
    reduces fewer items at the same depth. Saying so stops the copy reading as if the session
    were currently unreduced, which is what made the old suppression look safe.
    """
    cfg = config if config is not None else DeloadConfig.load()
    effects = (
        f"fewer sets, load x{cfg.load_multiplier:.2f}, RIR +{cfg.rir_add}"
    )
    if local is None:
        return (
            f"{scheduled.reason}. Accepting applies the full deload"
            f" -- {effects} -- for the rest of the window."
        )
    labels = sorted({
        str(row["label"]) for row in local.attribution if row.get("label")
    })
    what = ", ".join(labels) if labels else "the affected lifts"
    return (
        f"{scheduled.reason}. A local deload is already reducing {what};"
        f" accepting applies the full deload -- {effects} -- for the rest of the window."
    )


def deferral_reconsiderable(
    scheduled: DeloadDecision | None, *, issuance_id: str | None = None,
) -> bool:
    """Whether a deferred event must be presented again, decided by issuance, not by a clock.

    A deferral covers exactly the issuance that recorded it (``reconsider_after_issuance_id``).
    Every later issuance is the next eligible issuance and asks again, so a deferral cannot
    silently become acceptance. Without an issuance in hand - the programme header and the nudge
    describe state rather than a request - the deferral is still in force and the event is not
    an actionable suggestion.

    This is the single rule for prescription issuance, the programme header and the nudge, and
    it never consults the calendar.
    """
    if scheduled is None or scheduled.owner_decision != "deferred":
        return False
    if issuance_id is None:
        return False
    if scheduled.owner_reconsider_after == UNCONSUMED_ISSUANCE:
        # Taken from the standing card before any prescription existed: the next issuance
        # spends it rather than asking again immediately.
        return False
    return issuance_id != scheduled.owner_reconsider_after


def scheduled_reason(conn, as_of: str, *, config: DeloadConfig | None = None) -> str | None:
    """Return a reason when `as_of` falls in a scheduled deload week, else None."""
    cfg = config if config is not None else DeloadConfig.load()
    event = _scheduled_event_context(conn, as_of, cfg)
    return event["reason"] if event is not None else None


def _scheduled_event_context(conn, as_of: str, config: DeloadConfig) -> dict | None:
    """The occurrence due on `as_of`, or None when no scheduled deload is due."""
    occurrence = _scheduled_occurrence(conn, as_of, config)
    return occurrence if occurrence is not None and occurrence["due"] else None


def _scheduled_occurrence(
    conn, as_of: str, config: DeloadConfig,
) -> dict | None:
    """The latest scheduled occurrence at or before `as_of`, due or not.

    The event identity is returned even when `as_of` is past its window, because the schedule
    needs it to retire an older unresolved deferral: a block that has come due replaces the
    previous block's answer whether or not the athlete requested a prescription during it.
    """
    if not config.enabled or not config.scheduled_enabled:
        return None
    profile = queries.athlete_profile(conn, as_of=as_of) or {}
    anchor_raw = profile.get("block_start_date")
    if not anchor_raw:
        return None
    anchor = dt.date.fromisoformat(str(anchor_raw))
    current = dt.date.fromisoformat(as_of)
    if current < anchor:
        return None
    # A scheduled break suppresses the deload while active and restarts the clock on its
    # first day back.
    breaks = [item for item in breaks_feature.all_breaks(conn) if not item.cancelled]
    if any(item.covers(current.isoformat()) for item in breaks):
        return None
    latest_end = None
    for item in breaks:
        end = dt.date.fromisoformat(item.ends_on)
        if end < anchor or end > current:
            continue
        if latest_end is None or end > latest_end:
            latest_end = end
    if latest_end is not None:
        anchor = latest_end + dt.timedelta(days=1)

    postponed = queries.latest_scheduled_deload_postponement(
        conn, as_of=current.isoformat()
    )
    postponed_until = None
    if postponed is not None:
        recorded_on = dt.date.fromisoformat(postponed["recorded_on"])
        if latest_end is None or recorded_on > latest_end:
            postponed_until = dt.date.fromisoformat(postponed["postponed_until"])
            anchor = postponed_until - dt.timedelta(weeks=config.every_weeks - 1)

    week = (current - anchor).days // 7 + 1
    if week < 1:
        return None
    # Every occurrence is a block of `every_weeks` weeks ending in its seven-day window; the
    # latest one at or before today is the newest block the schedule has produced.
    occurrence = week // config.every_weeks
    if occurrence < 1:
        return None
    window_start = anchor + dt.timedelta(
        weeks=(occurrence * config.every_weeks) - 1
    )
    window_end = window_start + dt.timedelta(days=6)
    due_week = occurrence * config.every_weeks
    reason = (
        f"scheduled deload (postponed window starting {postponed_until}; "
        f"every {config.every_weeks} weeks)"
        if postponed_until is not None and current >= postponed_until
        else f"scheduled deload (block week {due_week}; every {config.every_weeks} weeks)"
    )
    return {
        "reason": reason,
        "block_week": due_week,
        "schedule_anchor": anchor,
        "window_starts_on": window_start,
        "window_ends_on": window_end,
        "event_id": f"scheduled:{anchor.isoformat()}:{window_start.isoformat()}",
        "due": window_start <= current <= window_end,
    }


def record_scheduled_decision(
    conn,
    *,
    event: DeloadDecision,
    decision: str,
    expected_decision_id: int | None,
    operation_id: str,
    issuance_id: str | None,
    decided_at: str,
) -> int:
    choice_map = {"accept": "accepted", "defer": "deferred", "dismiss": "dismissed"}
    persisted = choice_map.get(decision) if isinstance(decision, str) else None
    if persisted is None:
        raise ScheduledDeloadDecisionError(
            "decision must be accept, defer, or dismiss",
            code="validation_failed",
            status=400,
        )
    operation = operation_id.strip() if isinstance(operation_id, str) else ""
    if not operation or len(operation) > 128 or not operation.isascii():
        raise ScheduledDeloadDecisionError(
            "operation_id must be 1-128 ASCII characters",
            code="validation_failed",
            status=400,
        )
    if not event.event_id or not event.schedule_anchor or not event.window_starts_on \
            or not event.window_ends_on:
        raise ScheduledDeloadDecisionError(
            "scheduled deload event is incomplete",
            code="deload_event_changed",
            status=409,
        )
    existing_operation = queries.scheduled_deload_decision_by_operation(
        conn, operation
    )
    if existing_operation is not None:
        if (
            existing_operation["event_id"] != event.event_id
            or existing_operation["decision"] != persisted
        ):
            raise ScheduledDeloadDecisionError(
                "operation_id was already used for a different deload decision",
                code="idempotency_conflict",
                status=409,
            )
        return int(existing_operation["decision_id"])

    latest = queries.latest_scheduled_deload_decision(conn, event.event_id)
    latest_id = int(latest["decision_id"]) if latest else None
    if latest_id != expected_decision_id:
        raise ScheduledDeloadDecisionError(
            "the scheduled-deload decision changed; refresh and try again",
            code="decision_changed",
            status=409,
        )
    if latest is not None and latest["decision"] in {"accepted", "dismissed"}:
        raise ScheduledDeloadDecisionError(
            "this scheduled deload already has a final decision",
            code="decision_already_final",
            status=409,
        )

    consumed = (issuance_id or "").strip() or UNCONSUMED_ISSUANCE
    return repositories.append_scheduled_deload_decision(
        conn,
        event_id=event.event_id,
        schedule_anchor=event.schedule_anchor,
        window_starts_on=event.window_starts_on,
        window_ends_on=event.window_ends_on,
        decision=persisted,
        decided_at=decided_at,
        operation_id=operation,
        consumed_by_issuance_id=consumed,
        reconsider_after_issuance_id=(
            consumed if persisted == "deferred" else None
        ),
    )


def consume_unissued_deferral(
    conn, scheduled: DeloadDecision | None, *, issuance_id: str,
) -> DeloadDecision | None:
    """Spend a deferral taken from the standing card on the next issuance.

    The ledger is append-only, so "this issuance used the deferral" is recorded by appending a
    second deferred row for the same event rather than updating the first. The schedule is
    untouched: same event id, same window.
    """
    if scheduled is None or scheduled.owner_decision != "deferred":
        return scheduled
    if scheduled.owner_reconsider_after != UNCONSUMED_ISSUANCE:
        return scheduled
    assert scheduled.event_id is not None
    assert scheduled.schedule_anchor is not None
    assert scheduled.window_starts_on is not None
    assert scheduled.window_ends_on is not None
    # Idempotency: a retried request with the same issuance id must not append twice.
    latest = queries.latest_scheduled_deload_decision(conn, scheduled.event_id)
    if latest is not None and latest["consumed_by_issuance_id"] == issuance_id:
        return replace(
            scheduled,
            owner_decision_id=int(latest["decision_id"]),
            owner_reconsider_after=issuance_id,
        )
    now = dt.datetime.now(dt.UTC).isoformat()
    decision_id = repositories.append_scheduled_deload_decision(
        conn,
        event_id=scheduled.event_id,
        schedule_anchor=scheduled.schedule_anchor,
        window_starts_on=scheduled.window_starts_on,
        window_ends_on=scheduled.window_ends_on,
        decision="deferred",
        decided_at=now,
        operation_id=f"deferral-at-issuance:{scheduled.owner_decision_id}:{issuance_id}",
        consumed_by_issuance_id=issuance_id,
        reconsider_after_issuance_id=issuance_id,
    )
    return replace(
        scheduled,
        owner_decision_id=int(decision_id),
        owner_reconsider_after=issuance_id,
        owner_decided_on=now[:10],
    )


def postpone_scheduled_deload(
    conn,
    *,
    event: DeloadDecision,
    postponed_until: str,
    recorded_on: str,
    operation_id: str,
    config: DeloadConfig | None = None,
) -> dict[str, Any]:
    """Move the scheduled deload week to `postponed_until`, re-anchoring the cycle.

    This is not a snooze: the anchor moves, so this block's deload and every later one follow
    the new date. The record is append-only and keyed by the operation id, so a retry cannot
    move the schedule twice (DEC-PROGRAMME-19).
    """
    cfg = config if config is not None else DeloadConfig.load()
    if not event.event_id or not event.schedule_anchor:
        raise ScheduledDeloadDecisionError(
            "scheduled deload event is incomplete",
            code="deload_event_changed", status=409,
        )
    current = queries.latest_scheduled_deload_decision(conn, event.event_id)
    if current is not None and current["decision"] in {"accepted", "dismissed"}:
        raise ScheduledDeloadDecisionError(
            "this scheduled deload already has a final decision",
            code="decision_already_final", status=409,
        )
    try:
        target = dt.date.fromisoformat(str(postponed_until))
        today = dt.date.fromisoformat(str(recorded_on))
    except ValueError as exc:
        raise ScheduledDeloadDecisionError(
            "postponed_until must be an ISO date",
            code="validation_failed", status=400,
        ) from exc
    if target <= today:
        raise ScheduledDeloadDecisionError(
            "postponed_until must be after today",
            code="validation_failed", status=400,
        )
    if target > today + dt.timedelta(weeks=cfg.every_weeks + 2):
        raise ScheduledDeloadDecisionError(
            f"postponed_until must be within {cfg.every_weeks + 2} weeks",
            code="validation_failed", status=400,
        )
    operation = operation_id.strip()
    existing = queries.scheduled_deload_postponement_by_operation(conn, operation)
    if existing is not None:
        if existing["postponed_until"] != target.isoformat():
            raise ScheduledDeloadDecisionError(
                "operation_id was already used for a different postponement",
                code="idempotency_conflict", status=409,
            )
        return {
            "ok": True,
            "event_id": event.event_id,
            "postponed_until": existing["postponed_until"],
        }
    repositories.append_scheduled_deload_postponement(
        conn,
        postponed_until=target.isoformat(),
        recorded_on=today.isoformat(),
        operation_id=operation,
    )
    return {
        "ok": True,
        "event_id": event.event_id,
        "postponed_until": target.isoformat(),
    }


def reactive_reason(

    conn, as_of: str, *, history: History | None = None,
    config: DeloadConfig | None = None,
) -> str | None:
    """The configured reactive trigger reason, or None."""
    return reactive_evaluation(
        conn, as_of, history=history, config=config
    ).reason


def reactive_evaluation(
    conn, as_of: str, *, history: History | None = None,
    config: DeloadConfig | None = None,
) -> ReactiveEvaluation:
    """Evaluate both automatic triggers and keep a failed spinal evaluation visible.

    The spinal trigger is a safety input. A rule-document, missing-rule or malformed-week
    failure means it could not be evaluated; the prescription may still be built, but the
    caller receives `status="failed"` and the error, never a silent negative.
    """
    cfg = config if config is not None else DeloadConfig.load()
    if not cfg.enabled or not cfg.reactive_enabled:
        return ReactiveEvaluation(status="disabled")

    failures: list[dict[str, str]] = []
    try:
        spinal = _spinal_evaluation(conn, as_of, history, cfg)
    except SPINAL_EVALUATION_ERRORS as exc:
        error = f"{type(exc).__name__}: {exc}"
        spinal = {
            "status": "failed",
            "trigger": "spinal_overload",
            "error": error,
        }
        failures.append({"trigger": "spinal_overload", "error": error})

    if spinal.get("status") == "activated":
        return ReactiveEvaluation(
            status="activated",
            reason=spinal.get("reason"),
            trigger="spinal_overload",
            failures=tuple(failures),
            spinal=spinal,
        )
    # The consecutive-flare trigger is regional now (DEC-PROGRAMME-16): a back flare runs
    # through the local deload with the region map, never as a whole-session deload.
    if failures or spinal.get("status") == "failed":
        return ReactiveEvaluation(
            status="failed",
            failures=tuple(failures),
            spinal=spinal,
        )
    return ReactiveEvaluation(
        status="not_activated",
        spinal=spinal,
    )


def _spinal_evaluation(
    conn, as_of: str, history: History | None, cfg: DeloadConfig,
) -> dict[str, Any]:
    document = load_document()
    from strength_coach.analytics import core as derived_core

    context = None
    if history is None:
        try:
            context = derived_core.weekly_context(conn, end=as_of)
        except (OSError, ValueError, KeyError, TypeError):
            # The derived cache is an optimisation; fall back to the rule context.
            context = None
    if context is None:
        context = RuleContext.from_store(conn, end=as_of, history=history)

    verdict = evaluate(
        document, context, rule_ids=("PRG-SPINE-001",)
    ).verdict("PRG-SPINE-001")
    details = verdict.details or {}
    costs = details.get("weighted_costs", {}) or {}
    cap = float(details.get("cap") or registry.spinal_params(document.rule("PRG-SPINE-001"))["cap"])
    weeks = sorted(costs)
    required = int(cfg.reactive_weeks)
    if required < 1:
        raise ValueError("reactive consecutive_weeks must be at least 1")

    selected = weeks[-required:]
    gaps: list[int] = []
    status_value = "not_activated"
    reason = None
    if len(selected) == required:
        dates = [_week_start(week) for week in selected]
        gaps = [
            (dates[index + 1] - dates[index]).days
            for index in range(len(dates) - 1)
        ]
        if all(gap == 7 for gap in gaps) and all(
            float(costs[week]) > cap for week in selected
        ):
            status_value = "activated"
            reason = (
                f"{required} consecutive weeks over the spinal cap ("
                + ", ".join(
                    f"{week}={float(costs[week]):g}" for week in selected
                )
                + f"; cap {cap:g})"
            )
    return {
        "status": status_value,
        "trigger": "spinal_overload",
        "required_weeks": required,
        "available_weeks": len(weeks),
        "weeks": selected,
        "gaps_days": gaps,
        "cap": cap,
        "costs": {week: costs[week] for week in selected},
        "reason": reason,
        # The deload scope: the lifts whose high-fatigue spinal flag composes this cost. A
        # spinal-overload deload never reduces unrelated work (DEC-PROGRAMME-16).
        "exercise_ids": tuple(sorted(
            exercise_id
            for exercise_id, entity in (context.entities or {}).items()
            if entity.get("high_fatigue_spinal", False)
        )),
    }


def _week_start(week: str) -> dt.date:
    try:
        return dt.date.fromisocalendar(int(week[:4]), int(week[6:]), 1)
    except (ValueError, IndexError) as exc:
        raise ValueError(f"invalid spinal week key {week!r}: {exc}") from exc


def _days_between(day: str, as_of: str) -> int:
    return (dt.date.fromisoformat(as_of) - dt.date.fromisoformat(str(day)[:10])).days


def _entry_flare(entry: dict | None) -> bool | None:
    """Flare state of one reading: True, False, or None when there is no reading."""
    if entry is None:
        return None
    return flare_from(int(entry["level"]))


def _attribution_scope(
    cfg: DeloadConfig,
    rule: injury_signal.RegionRule,
    run: list[dict],
    linked: tuple[str, ...],
    *,
    stale: bool,
    taxonomy: exercises.Taxonomy,
) -> tuple[str, list[dict], list[dict]]:
    """Resolve one region's local-deload scope from the athlete's attribution.

    `attributed` is returned only when at least one qualifying exposure carries a usable
    attribution: an explicit lift, confidence `likely`/`strong`, a lift in the region's linked
    set, fresh evidence, and a region that does not keep the map by policy (the low back). With
    no usable attribution the full region map is kept. Anything present but unusable is returned
    as a note so the fallback is visible in the diagnostics, never silent (DEC-PROGRAMME-15).
    """
    if cfg.local_scope != "attributed":
        return "mapped", [], []
    supplied = [item for item in run if item.get("attributed_session_id")]
    if not supplied:
        return "mapped", [], []
    if rule.region in ATTRIBUTION_SCOPE_EXCLUDED_REGIONS:
        return "mapped", [], [_note(item, "low_back_excluded") for item in supplied]
    if stale:
        return "mapped", [], [_note(item, "stale_evidence") for item in supplied]
    entities = taxonomy.entities
    usable: list[dict] = []
    notes: list[dict] = []
    for item in supplied:
        exercise_id = item.get("attributed_exercise_id")
        confidence = item.get("attribution_confidence")
        if exercise_id is None:
            notes.append(_note(item, "session_only"))
            continue
        if confidence not in ATTRIBUTION_SCOPE_CONFIDENCES:
            notes.append(_note(item, "low_confidence", confidence=confidence))
            continue
        if exercise_id not in linked:
            notes.append(_note(item, "not_in_region_map", exercise_id=exercise_id))
            continue
        entity = entities.get(str(exercise_id)) or {}
        usable.append({
            "exercise_id": str(exercise_id),
            "label": str(entity.get("display") or exercise_id),
            "confidence": str(confidence),
            "exposure_on": item["exposure_on"],
            "region": rule.region,
        })
    if not usable:
        return "mapped", [], notes
    # Union across the qualifying run; one row per lift keeps a repeated attribution from
    # appearing twice. The set, not the single latest reading, is the safe scope.
    unique: dict[str, dict] = {}
    for row in usable:
        unique.setdefault(row["exercise_id"], row)
    return "attributed", sorted(unique.values(), key=lambda row: row["exercise_id"]), notes


def _note(item: dict, reason: str, **extra: Any) -> dict:
    """One machine-readable reason an attribution did not narrow the scope."""
    return {"exposure_on": item["exposure_on"], "reason": reason, **extra}


def _exposure_reading(conn, day: str, rule) -> dict | None:
    """The reading for one loaded exposure, or None when that exposure has no evidence.

    Bound to the exposure by construction: a reading describes the session it followed,
    so it is the same day (any timing) or the next morning. Age is deliberately not a
    reason to drop it: stale evidence keeps the deload and is flagged, because missing is
    not recovery (DEC-PROGRAMME-14). What age must not do is let one reading describe a
    different exposure (DEC-PROGRAMME-21).
    """
    return queries.exposure_symptom(conn, day, region=rule.region)


def local_evaluation(conn, as_of: str, *, config: DeloadConfig | None = None,
                     injury_config: injury_signal.InjuryConfig | None = None,
                     ) -> tuple[list[dict], dict[str, Any]]:
    """Regions whose recent relevant exposures are flaring, newest first.

    A region qualifies when two things hold:

    1. its latest observation at or before as_of (any timing -- a flare logged after a
       session is still an active flare) is a flare, and
    2. the leading run of relevant exposures within lookback_days contains at least
       consecutive_flares flaring sessions.

    Relevance reuses the injury signal's own exposure model, so a session counts only when the
    weighted working sets reach the region's min_session_load. An exposure with no reading is
    skipped: it is neither evidence of a flare nor evidence of recovery. A clear reading at an
    exposure stops the run, which is how a non-flaring observation resets the sequence.

    Only regions whose policy.deload is enabled are considered. Every shipped region enables
    it, so this mechanism is live: the back response it joins is unchanged because the reducer
    compares against the factor already applied, so a local deload cannot double the cut
    (DEC-SYMPTOM-06, DEC-PROGRAMME-14).
    """
    cfg = config if config is not None else DeloadConfig.load()
    if not cfg.enabled or not cfg.reactive_enabled or not cfg.local_enabled:
        return [], {"status": "disabled", "scope": cfg.local_scope}
    try:
        injury = injury_config if injury_config is not None else injury_signal.InjuryConfig.load()
        taxonomy = exercises.taxonomy()
    except LOCAL_EVALUATION_ERRORS as exc:
        error = f"{type(exc).__name__}: {exc}"
        return [], {
            "status": "failed",
            "scope": cfg.local_scope,
            "failures": [{"trigger": "local_deload", "error": error}],
        }
    start = (
        dt.date.fromisoformat(as_of) - dt.timedelta(days=cfg.local_lookback_days)
    ).isoformat()
    found: list[dict] = []
    for rule in injury.regions.values():
        if not rule.deload_enabled:
            continue
        latest = queries.latest_region_symptom(conn, as_of, region=rule.region)
        if _entry_flare(latest) is not True:
            continue
        assert latest is not None
        loaded = injury_signal.loaded_dates_for(conn, rule, start, as_of, taxonomy)
        run: list[dict] = []
        for day in sorted(loaded, reverse=True):
            entry = _exposure_reading(conn, day, rule)
            state = _entry_flare(entry)
            if state is None:
                continue          # unknown exposure: no evidence either way
            if state is not True:
                break             # a clear reading ends the sequence
            assert entry is not None
            run.append({
                "exposure_on": day,
                "level": int(entry["level"]),
                "observed_on": str(entry["logged_on"]),
                "timing": str(entry["timing"]),
                # Read here so scope resolution needs no second query; absent means no
                # attribution on that reading, not an unusable one.
                "attributed_session_id": entry.get("attributed_session_id"),
                "attributed_exercise_id": entry.get("attributed_exercise_id"),
                "attribution_confidence": entry.get("attribution_confidence"),
            })
            if len(run) >= cfg.reactive_flares:
                break
        if len(run) < cfg.reactive_flares:
            continue
        age = _days_between(str(latest["logged_on"]), as_of)
        # A reading older than the signal's own staleness bound cannot support a claim about
        # today, so the deload stays (missing is not recovery) and the warning says so.
        stale = age > rule.max_entry_age_days
        linked = tuple(injury_signal.linked_exercises(rule, taxonomy))
        scope_source, attribution, notes = _attribution_scope(
            cfg, rule, run, linked, stale=stale, taxonomy=taxonomy
        )
        exercise_ids = (
            tuple(sorted({item["exercise_id"] for item in attribution}))
            if scope_source == "attributed" else linked
        )
        found.append({
            "region": rule.region,
            "label": rule.label,
            "exposures": tuple(run),
            "latest": {
                "level": int(latest["level"]),
                "on": str(latest["logged_on"]),
                "timing": str(latest["timing"]),
                "age_days": age,
            },
            "exercise_ids": exercise_ids,
            "patterns": tuple(sorted(set(rule.direct.patterns) | set(rule.indirect.patterns))),
            "scope_source": scope_source,
            "attribution": tuple(attribution),
            "attribution_notes": tuple(notes),
            "stale": stale,
        })
    return found, {
        "status": "activated" if found else "not_activated",
        "regions": [item["region"] for item in found],
        "scope": cfg.local_scope,
        "attribution_notes": [
            note for item in found for note in item["attribution_notes"]
        ],
    }


def local_deloads(conn, as_of: str, *, config: DeloadConfig | None = None,
                  injury_config: injury_signal.InjuryConfig | None = None,
                  diagnostics: dict[str, Any] | None = None) -> list[dict]:
    """Compatibility wrapper returning only the regional findings."""
    active, evaluation = local_evaluation(
        conn, as_of, config=config, injury_config=injury_config
    )
    if diagnostics is not None:
        diagnostics.clear()
        diagnostics.update(evaluation)
    return active


def local_decision(
    conn, as_of: str, *, config: DeloadConfig | None = None,
    injury_config: injury_signal.InjuryConfig | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> DeloadDecision | None:
    """One scoped decision covering every region that qualifies, or None.

    Regions merge into a single decision so the reducer applies the modifier once. Because the
    modifiers are region-independent by design (one set, one load factor, one RIR step),
    "most protective" is not a choice between values -- it is the union of the scopes.
    """
    cfg = config if config is not None else DeloadConfig.load()
    active, evaluation = local_evaluation(
        conn, as_of, config=cfg, injury_config=injury_config
    )
    if diagnostics is not None:
        diagnostics.clear()
        diagnostics.update(evaluation)
    if not active:
        return None
    regions = tuple(item["region"] for item in active)
    exercise_ids = tuple(sorted({
        exercise_id for item in active for exercise_id in item["exercise_ids"]
    }))
    patterns = tuple(sorted({pattern for item in active for pattern in item["patterns"]}))
    sources = {item["scope_source"] for item in active}
    if sources == {"attributed"}:
        scope_source = "attributed"
    elif "attributed" in sources:
        scope_source = "mixed"
    else:
        scope_source = "mapped"
    attribution = tuple(sorted(
        (row for item in active for row in item["attribution"]),
        key=lambda row: (row["region"], row["exercise_id"]),
    ))
    parts = []
    for item in active:
        exposures = ", ".join(
            f"{exposure['exposure_on']} level {exposure['level']}"
            for exposure in reversed(item["exposures"])
        )
        part = f"{item['label']} ({exposures}"
        if item["scope_source"] == "attributed":
            labels = ", ".join(row["label"] for row in item["attribution"])
            part += f"; scoped to {labels} from your attribution"
        elif item["attribution_notes"]:
            reasons = sorted({
                ATTRIBUTION_NOTE_LABELS.get(str(note["reason"]), str(note["reason"]))
                for note in item["attribution_notes"]
                if note["reason"] is not None
            })
            part += f"; attribution not used ({', '.join(reasons)})"
        part += ")"
        parts.append(part)
    stale = [item["label"] for item in active if item["stale"]]
    reason = "local reactive deload -- " + "; ".join(parts)
    if stale:
        reason += (
            f"; evidence is stale for {', '.join(stale)} -- a level 0 reading clears it"
        )
    return DeloadDecision(
        reason,
        "reactive_local",
        block_week=_block_week(conn, as_of),
        scope="local",
        regions=regions,
        patterns=patterns,
        exercise_ids=exercise_ids,
        scope_source=scope_source,
        attribution=attribution,
        evidence=tuple(active),
        policy="reactive.local.v1",
    )


def scheduled_decision(
    conn, as_of: str, *, config: DeloadConfig | None = None,
    include_deferred: bool = False,
) -> DeloadDecision | None:
    """Return the scheduled-deload event and its persisted owner decision, if any."""
    cfg = config if config is not None else DeloadConfig.load()
    latest = _scheduled_occurrence(conn, as_of, cfg)
    event = latest if latest is not None and latest["due"] else None
    # A deferral on an older block is retired once the schedule has produced a newer one; the
    # decision row stays as history, it just stops being presentable.
    pending_deferral = (
        queries.latest_pending_scheduled_deload_deferral(
            conn,
            not_before_window=(
                latest["window_starts_on"].isoformat()
                if latest is not None else None
            ),
        )
        if include_deferred and latest is not None else None
    )
    if pending_deferral is not None and event is None:
        # Nothing is due and a deferral is still in force: the deferral is presented again at
        # the next issuance, which is what `deferral_reconsiderable` decides for the request.
        event = {
            "reason": (
                "scheduled deload (deferred; window "
                f"{pending_deferral['window_starts_on']} to "
                f"{pending_deferral['window_ends_on']})"
            ),
            "block_week": None,
            "schedule_anchor": dt.date.fromisoformat(
                pending_deferral["schedule_anchor"]
            ),
            "window_starts_on": dt.date.fromisoformat(
                pending_deferral["window_starts_on"]
            ),
            "window_ends_on": dt.date.fromisoformat(
                pending_deferral["window_ends_on"]
            ),
            "event_id": pending_deferral["event_id"],
        }
        stored = pending_deferral
    elif event is None:
        return None
    else:
        stored = queries.latest_scheduled_deload_decision(conn, event["event_id"])
    return DeloadDecision(
        reason=event["reason"],
        trigger="scheduled",
        block_week=event["block_week"],
        event_id=event["event_id"],
        schedule_anchor=event["schedule_anchor"].isoformat(),
        window_starts_on=event["window_starts_on"].isoformat(),
        window_ends_on=event["window_ends_on"].isoformat(),
        owner_decision=stored["decision"] if stored else None,
        owner_decision_id=int(stored["decision_id"]) if stored else None,
        owner_decided_on=str(stored["decided_at"])[:10] if stored else None,
        owner_reconsider_after=(
            stored["reconsider_after_issuance_id"] if stored else None
        ),
    )


def reactive_decision(
    conn, as_of: str, *, history: History | None = None,
    config: DeloadConfig | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> DeloadDecision | None:
    """Return an automatic reactive-deload decision for one date.

    The spinal trigger is evaluated first and pre-empts the regional policy. Its decision is
    scoped to the lifts that compose the spinal cost, so no automatic deload is full-session.

    `diagnostics`, when provided, is filled with the structured evaluation, including a failed
    spinal trigger. A failure does not become a decision; the prescription caller can still
    build and surface the diagnostic.
    """
    evaluation = reactive_evaluation(
        conn, as_of, history=history, config=config
    )
    if diagnostics is not None:
        diagnostics.clear()
        diagnostics.update(evaluation.as_dict())
    if evaluation.reason is not None:
        if diagnostics is not None:
            diagnostics["local"] = {"status": "not_evaluated"}
        # A spinal-overload deload reduces the lifts that compose the spinal cost, not the
        # whole session (DEC-PROGRAMME-16). The exercise set comes from the evaluation.
        spinal = evaluation.spinal or {}
        return DeloadDecision(
            evaluation.reason,
            "reactive",
            block_week=_block_week(conn, as_of),
            scope="spinal_cost",
            exercise_ids=tuple(spinal.get("exercise_ids") or ()),
            scope_source="spinal",
            policy="reactive.spinal.v1",
        )
    local_diagnostics: dict[str, Any] = {}
    decision = local_decision(
        conn, as_of, config=config, diagnostics=local_diagnostics
    )
    if diagnostics is not None:
        diagnostics["local"] = local_diagnostics
    return decision


def decision(
    conn, as_of: str, *, history: History | None = None,
    include_reactive: bool = True, config: DeloadConfig | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> DeloadDecision | None:
    """Combine scheduled and reactive triggers into one decision for one date.

    This is retained for callers that explicitly want the combined policy; the prescription
    path now separates a scheduled suggestion from an automatic reactive decision. When
    `diagnostics` is provided it carries the reactive evaluation, including a failed spinal
    trigger, so read-only reports do not turn a failure into "no deload".
    """
    cfg = config if config is not None else DeloadConfig.load()
    if diagnostics is not None:
        diagnostics.clear()
    if not cfg.enabled:
        if diagnostics is not None:
            diagnostics.update({"status": "disabled", "scheduled": None, "reactive": None})
        return None
    scheduled = scheduled_reason(conn, as_of, config=cfg)
    if include_reactive:
        evaluation = reactive_evaluation(
            conn, as_of, history=history, config=cfg
        )
        reactive = evaluation.reason
        if diagnostics is not None:
            diagnostics.update(evaluation.as_dict())
            diagnostics["scheduled"] = {
                "active": scheduled is not None,
                "reason": scheduled,
            }
    else:
        reactive = None
        if diagnostics is not None:
            diagnostics.update({
                "status": "not_requested",
                "reason": None,
                "scheduled": {"active": scheduled is not None, "reason": scheduled},
            })
    if scheduled and reactive:
        return DeloadDecision(
            f"{scheduled}; reactive trigger also active: {reactive}",
            "scheduled+reactive", block_week=_block_week(conn, as_of),
        )
    if scheduled:
        return DeloadDecision(scheduled, "scheduled", block_week=_block_week(conn, as_of))
    if reactive:
        return DeloadDecision(reactive, "reactive", block_week=_block_week(conn, as_of))
    return None


def _block_week(conn, as_of: str) -> int | None:
    profile = queries.athlete_profile(conn, as_of=as_of) or {}
    anchor_raw = profile.get("block_start_date")
    if not anchor_raw:
        return None
    anchor = dt.date.fromisoformat(str(anchor_raw))
    current = dt.date.fromisoformat(as_of)
    if current < anchor:
        return None
    return (current - anchor).days // 7 + 1
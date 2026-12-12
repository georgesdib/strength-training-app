"""The deterministic Day B prescription engine.

Python computes, the LLM explains (AGENTS.md §1). Every number here comes from a stored fact
or a config value, and every item carries the citations that justify it, so the rationale
validator can refuse a prescription whose reasoning does not resolve.

Order of operations is deliberate:

1. read history only up to `for_date` — no look-ahead, or a backtest would be a lie;
2. derive loads from e1RM (main lifts) or double progression (accessories);
3. apply the injury ceiling, which can only *reduce* a load;
4. validate executability, including the weekly spinal cap, using the same function the
   rule uses — so a prescription cannot satisfy the engine and violate the constitution.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping
from dataclasses import replace
from typing import Any

import numpy as np
import pandas as pd

from strength_coach import settings_profile
from strength_coach.domain import e1rm as e1rm_mod
from strength_coach.domain.athlete_state import suitability_values
from strength_coach.features import continuity_calibration, test_cadence, vbt_calibration
from strength_coach.features import e1rm_calibration as e1rm_calibration_feature
from strength_coach.features import e1rm_decay as e1rm_decay_feature
from strength_coach.features import e1rm_source as e1rm_source_feature
from strength_coach.features import exposure as exposure_ratio_feature
from strength_coach.features import high_intensity_exposure as exposure_feature
from strength_coach.features import injury_signal as injury_signal_mod
from strength_coach.features import lift_adjustment as lift_adjustment_feature
from strength_coach.features import recent_stress as recent_stress_feature
from strength_coach.features import volume as volume_feature
from strength_coach.features.vbt_settings import VbtSettings
from strength_coach.prescribe import config as config_mod
from strength_coach.prescribe import constraints as constraints_mod
from strength_coach.prescribe import deload as deload_mod
from strength_coach.prescribe import load_guard, loads, resolver_policy, resolver_settings, templates, warmup
from strength_coach.prescribe import minimum_session as minimum_session_mod
from strength_coach.prescribe import schemes as schemes_mod
from strength_coach.prescribe import selection as selection_mod
from strength_coach.prescribe import technique_throttle as technique_throttle_mod
from strength_coach.prescribe import time_fit as time_fit_mod
from strength_coach.prescribe import top_set as top_set_mod
from strength_coach.prescribe import undulation as undulation_mod
from strength_coach.prescribe import volume_budget as volume_budget_mod
from strength_coach.prescribe.models import Prescription, PrescriptionItem, VbtTarget
from strength_coach.rules import History, RuleContext, evaluate, load_document, registry
from strength_coach.rules import policy as policy_mod
from strength_coach.store import queries, repositories
from strength_coach.utils import exercises as exercises_mod

RULE_REF_RE = re.compile(r"^(PRG|MOD)(?:-[A-Z0-9]+)+-\d{3}$")
# The only remaining load cap is the injury ceiling and the per-lift adjustment.
# MOD-INJURY-001's threshold lives in the constitution; this id is only the lookup key.
INJURY_SET_CAP_MODIFIER = "MOD-INJURY-001"


def _primary_rir(items, primary_exercise: str | None) -> int | None:
    """The primary main lift's current RIR target, or None when it has none."""
    return next(
        (
            int(item.rir_target)
            for item in items
            if item.exercise_id == primary_exercise and item.rir_target is not None
        ),
        None,
    )


def _top_set_rir_bumps(
    base: int | None,
    after_adjustment: int | None,
    after_flare: int | None,
    final: int | None,
) -> tuple[int, str | None]:
    """Split the primary RIR rise into a per-lift step and a caution veto.

    Only the per-lift step may be absorbed by the top-set ceiling: the top set stays
    the hardest set of the session and the back-offs take the raised RIR. A back flare or a
    return-to-training gap raises the working RIR for a safety reason, so those keep the
    straight-set fallback instead of being flattened into a near-normal top set.
    """
    if base is None or final is None:
        return 0, None
    if after_adjustment is None:
        after_adjustment = base
    if after_flare is None:
        after_flare = after_adjustment
    adjustment = max(0, int(after_adjustment) - int(base))
    flare = max(0, int(after_flare) - int(after_adjustment))
    later = max(0, int(final) - int(after_flare))
    if flare:
        return adjustment, "back flare held the primary lift; straight sets"
    if later:
        return adjustment, "continuity caution held the primary lift; straight sets"
    return adjustment, None


def _accessory_fallback(
    conn,
    *,
    for_date: str,
    requested_session_type: str,
    options,
    resolver_mod,
) -> Prescription:
    """Build the safe accessory-only session used when no main lift is eligible."""
    fallback_options = replace(
        options,
        minimum_session=True,
        minimum_accessories_only=True,
        minimum_target_minutes=30,
    )
    resolved = resolver_mod.build_resolved(
        conn,
        for_date=for_date,
        session_type=minimum_session_mod.ACCESSORY_SESSION_TYPE,
        inputs=fallback_options,
    )
    signal = injury_signal_mod.compute(conn, for_date)
    active = list(signal.active_regions)
    base = templates.SessionTemplate.load(requested_session_type)
    main_slot = next(
        (slot for slot in base.slots if base.primary_exercise in slot.exercises),
        None,
    )
    pattern = (
        exercises_mod.taxonomy().entities.get(base.primary_exercise) or {}
    ).get("pattern")
    note = {
        "applied": True,
        "label": "Injury-modified accessory session",
        "cause": "injury" if active else "mixed",
        "fallback": "accessory_only",
        "requested_session_type": requested_session_type,
        "omitted_slots": [
            {
                "slot": main_slot.id if main_slot is not None else None,
                "cause": "injury" if active else "mixed",
                "reason": "no automatically eligible main lift",
            }
        ],
        "omitted_required_patterns": [pattern] if pattern else [],
        "active_regions": active,
        "target_minutes": 30,
    }
    notes = dict(resolved.prescription.notes)
    notes["injury_modified"] = note
    warnings = resolved.prescription.warnings + (
        f"accessory-only session: no eligible main lift for the requested "
        f"{requested_session_type!r} session",
    )
    return replace(resolved.prescription, notes=notes, warnings=warnings)


def build_prescription(
    conn,
    *,
    for_date: str,
    session_type: str = "hinge",
    document=None,
    thresholds: config_mod.Thresholds | None = None,
    template: templates.SessionTemplate | None = None,
    undulation: undulation_mod.Undulation | None = None,
    history: History | None = None,
    vbt: vbt_calibration.CalibrationResult | None = None,
    apply_selection: bool = False,
    selection_confirmed: bool = False,
    minimum_session: bool = False,
    minimum_target_minutes: int | None = None,
    minimum_include_main: bool = False,
    minimum_accessories_only: bool = False,
    technique_throttle: bool = False,
    technique_throttle_pattern: str | Collection[str] | None = None,
    deload_decision: Any | None = None,
    deload_diagnostics: Mapping[str, Any] | None = None,
    drop_confirmed: bool = False,
    top_set_intent: str | None = None,
    use_resolver: bool | None = None,
    projected_items: tuple[Mapping[str, Any], ...] = (),
    projected_sessions: int = 0,
) -> Prescription:
    """Generate the deterministic session for `for_date`.

    `history` and `vbt` are optional precomputed inputs for callers that build more than one
    prescription from the same past (the programme forecast): the enriched frame and the VBT
    calibration do not change with the forecast date, so recomputing them per entry is waste.
    `use_resolver=None` follows the stored flag, `False` forces the fixed template path (used by
    the evaluator and forecast) and `True` requires the resolver.
    """
    # The maximum is a required athlete decision, not a fallback. Every build path fails
    # before doing work when the effective profile version has no positive value.
    required_minutes = time_fit_mod.required_target(conn, for_date)
    resolver_enabled = False
    if use_resolver is not False:
        resolver_enabled = resolver_settings.ResolverSettings.load(conn, for_date).enabled
        if use_resolver is True:
            if not resolver_enabled:
                from strength_coach.prescribe.resolver import ResolverBuildError

                raise ResolverBuildError(
                    "dispatch",
                    "resolver mode was explicitly requested but resolver.enabled is false; "
                    "enable Settings -> Resolver or pass use_resolver=False",
                )
            if template is not None:
                from strength_coach.prescribe.resolver import ResolverBuildError

                raise ResolverBuildError(
                    "dispatch",
                    "resolver mode cannot accept an explicit template; omit template or "
                    "pass use_resolver=False",
                )
        elif resolver_enabled and template is not None:
            from strength_coach.prescribe.resolver import ResolverBuildError

            raise ResolverBuildError(
                "dispatch",
                "resolver.enabled is on but an explicit template was supplied; pass "
                "use_resolver=False for the fixed-template path",
            )
    accessory_requested = (
        session_type == minimum_session_mod.ACCESSORY_SESSION_TYPE
        or minimum_accessories_only
    )
    if accessory_requested and use_resolver is False and template is not None:
        # The evaluator builds the already-shaped synthetic accessory template through the
        # fixed read-only path; it must not recurse into resolver dispatch.
        accessory_requested = False
    if accessory_requested:
        if use_resolver is False or not resolver_enabled:
            from strength_coach.prescribe.resolver import ResolverBuildError

            raise ResolverBuildError(
                "dispatch",
                "accessory-only sessions require the resolver; enable Settings -> Resolver",
            )
        if template is not None:
            from strength_coach.prescribe.resolver import ResolverBuildError

            raise ResolverBuildError(
                "dispatch", "accessory-only sessions cannot accept an explicit template",
            )
        session_type = minimum_session_mod.ACCESSORY_SESSION_TYPE
        minimum_session = True
        minimum_accessories_only = True
        if minimum_target_minutes is None:
            minimum_target_minutes = required_minutes
    if resolver_enabled:
        from strength_coach.prescribe import resolver
        from strength_coach.prescribe.evaluator import EvaluationInputs

        options = EvaluationInputs(
            document=document,
            thresholds=thresholds,
            undulation=undulation,
            history=history,
            vbt=vbt,
            apply_selection=apply_selection,
            selection_confirmed=selection_confirmed,
            minimum_session=minimum_session,
            minimum_target_minutes=minimum_target_minutes,
            minimum_include_main=minimum_include_main,
            minimum_accessories_only=minimum_accessories_only,
            technique_throttle=technique_throttle,
            technique_throttle_pattern=technique_throttle_pattern,
            deload_decision=deload_decision,
            drop_confirmed=drop_confirmed,
            top_set_intent=top_set_intent,
            projected_items=projected_items,
            projected_sessions=projected_sessions,
        )
        requested_type = session_type
        try:
            resolved = resolver.build_resolved(
                conn,
                for_date=for_date,
                session_type=session_type,
                inputs=options,
            )
        except resolver.ResolverBuildError as exc:
            if (
                exc.details.get("no_main_lift")
                and requested_type != minimum_session_mod.ACCESSORY_SESSION_TYPE
            ):
                return _accessory_fallback(
                    conn,
                    for_date=for_date,
                    requested_session_type=requested_type,
                    options=options,
                    resolver_mod=resolver,
                )
            raise
        return resolved.prescription

    if minimum_accessories_only:
        raise ValueError(
            "accessories-only minimum session requires the resolver; "
            "disable the option or enable Settings -> Resolver"
        )
    resolved = settings_profile.feature_settings(conn, for_date)
    resolver_cfg = resolver_settings.ResolverSettings.load(conn, for_date)
    document = document or load_document()
    thresholds = thresholds or resolved.thresholds
    budget_config = volume_budget_mod.BudgetConfig.load(conn=conn, on_date=for_date)
    budget_config = replace(
        budget_config,
        set_accounting=resolved.volume.set_accounting,
        indirect_by_group=resolved.volume.indirect_by_group or {},
    )
    requested_session_type = session_type
    drop_plan = volume_budget_mod.plan_drop(
        conn, for_date, session_type, config=budget_config, confirmed=drop_confirmed,
        projected_items=projected_items, projected_sessions=projected_sessions,
    )
    drop_applied = bool(drop_plan.get("applied"))
    if drop_applied:
        session_type = str(drop_plan["session_type"])
        template = drop_plan["template"]
    elif template is None:
        template = templates.SessionTemplate.load(session_type)
    undulation = undulation or resolved.undulation

    context = RuleContext.from_store(
        conn, end=for_date, rep_ranges=templates.all_rep_ranges(), history=history,
        spinal_cap=resolved.spinal_cap, spinal_costs=resolved.spinal_costs,
    )
    policy_result = evaluate(document, context)
    decisions = policy_result.verdict("PRG-DP-001").details.get("decisions", {})
    exposure_status = exposure_feature.status(conn, for_date, config=resolved.exposure)

    items: list[PrescriptionItem] = []
    warnings: list[str] = []
    same_date_sessions = queries.sessions(conn, start=for_date, end=for_date)
    same_date_note = None
    if not same_date_sessions.empty:
        same_date_note = {
            "session_ids": [str(value) for value in same_date_sessions["session_id"]],
            "session_types": [str(value) for value in same_date_sessions["session_type"]],
        }
        warnings.append(
            f"same-date session recorded on {for_date} "
            f"({', '.join(same_date_note['session_ids'])}); this plan is a revision and the "
            "date's recorded sets are excluded from week accounting"
        )
    if drop_applied:
        if session_type == "technique":
            warnings.append(
                "MOD-VOL-005: week is at/above the high tolerance band; technique session"
            )
        else:
            warnings.append(
                "MOD-VOL-005: volume fill; "
                f"{drop_plan['note']['original_session_type']} main/accessories removed"
            )
    elif drop_plan.get("status") == "competition_confirmation":
        warnings.append(f"MOD-VOL-005: drop held: {drop_plan.get('note')}")
    if exposure_status.status != "clear":
        warnings.append(
            f"high-intensity exposure: {exposure_status.reason}"
            + (f"; next maximal exposure allowed on {exposure_status.next_maximal_on}"
               if exposure_status.next_maximal_on else "")
        )
    selection_rows: dict[str, selection_mod.SlotSelection] = {}
    selection_notes: list[dict] = []
    if apply_selection:
        selected = selection_mod.select(
            conn, context, for_date, session_type,
        )
        selection_rows = {row.slot_id: row for row in selected}
        selection_notes = [row.as_dict() for row in selected]

    e1rm_factors = e1rm_calibration_feature.factors(
        conn, for_date, window_days=thresholds.e1rm_window_days,
        config=resolved.calibration, decay_config=resolved.decay,
    )
    for index, slot in enumerate(template.slots):
        selected_row = selection_rows.get(slot.id)
        selected_exercise = None
        if selected_row is not None and selected_row.changed:
            if selected_row.comparison_class == "C":
                blocked = "different lift/load basis; never automatic"
            elif selected_row.comparison_class == "B" and not selection_confirmed:
                blocked = "near-comparable substitution requires confirmation"
            else:
                blocked = None
            if blocked is None:
                selected_exercise = selected_row.suggested
            else:
                warnings.append(
                    f"selection skipped for {slot.id}: {selected_row.suggested} "
                    f"({blocked})"
                )
                note = next(
                    (row for row in selection_notes if row["slot_id"] == slot.id), None
                )
                if note is not None:
                    note["blocked_reason"] = blocked
        item, slot_warnings = build_item(
            conn, context, slot, index, thresholds, for_date, decisions, template,
            calibration_factors=e1rm_factors, exercise_id=selected_exercise,
        )
        if selected_exercise is not None:
            item = replace(
                item,
                rationale_refs=item.rationale_refs + ("MOD-SELECT-001",),
            )
            note = next(
                (row for row in selection_notes if row["slot_id"] == slot.id), None
            )
            if note is not None:
                note["applied"] = True
            warnings.append(
                f"MOD-SELECT-001: {slot.id} selected {selected_exercise} "
                f"({selected_row.source}, {selected_row.comparison_class}); "
                f"load re-solved from its own history"
            )
        items.append(item)
        warnings.extend(slot_warnings)
    dup_plan = None
    if undulation.enabled and context.block_week_index:
        items, dup_warnings, dup_plan = _apply_undulation(
            conn, context, tuple(items), template, thresholds, for_date, decisions, undulation,
            maximal_hinge_allowed=resolved.maximal_hinge_allowed,
            calibration_factors=e1rm_factors,
        )
        warnings.extend(dup_warnings)

    base_primary_rir = _primary_rir(items, template.primary_exercise)
    primary_scheme: str | None = None
    if dup_plan:
        primary_scheme = str(dup_plan.get("main") or "") or None
        if primary_scheme is not None:
            schemes = schemes_mod.Schemes.load()
            primary_item = next(
                (item for item in items if item.exercise_id == template.primary_exercise),
                None,
            )
            if primary_item is not None and not schemes.applicable(
                primary_scheme,
                exercise_id=primary_item.exercise_id,
                essential=primary_item.essential,
                maximal_hinge_allowed=resolved.maximal_hinge_allowed,
            ):
                primary_scheme = "strength"

    fallback_level = "full"
    # Injury status is needed for the injury ceiling, so compute it before applying the
    # per-lift adjustment. It is also used later for advisory warnings.
    injury = injury_signal_mod.compute(
        conn, for_date, ramp_week=context.block_week_index
    )
    vbt_cal = (
        vbt if vbt is not None else _calibration_for(context, for_date, resolved.vbt)
    )
    (items, reduction_level, reduction_warnings, reduction_factors,
     lift_adjustment) = _apply_injury_and_lift(
        conn, context, tuple(items), for_date, injury, calibration=vbt_cal,
    )
    if reduction_level == "fatigue_reduced":
        fallback_level = "fatigue_reduced"
    warnings.extend(reduction_warnings)
    post_adjustment_primary_rir = _primary_rir(items, template.primary_exercise)
    post_flare_primary_rir = post_adjustment_primary_rir

    flare_note: dict[str, list[str]] = {}
    if context.symptom_flare is True:
        # Effort hold runs after the per-lift adjustment; the erector dose ceiling follows it. Keeping the
        # hold out of build_item stops a low-adjustment case from solving load at a harder RIR
        # and then displaying a higher RIR (DEC-BACK-03).
        mild = int(context.symptom_level or 0) == 1
        items, flare_hold = _apply_back_flare_effort(
            tuple(items), context, thresholds,
            target_rir=(thresholds.back_flare_mild_main_rir if mild else None),
        )
        if mild:
            flare_dose = ()
        else:
            items, flare_dose = _apply_back_flare_dose(tuple(items), context, thresholds)
        held = list(flare_hold)
        reviewed = [item.exercise_id for item in items if item.flare == "reviewed"]
        parts = []
        if held:
            parts.append("held " + ", ".join(held))
        if flare_dose:
            parts.append("erector dose " + ", ".join(flare_dose))
        if reviewed:
            parts.append("reviewed unchanged " + ", ".join(reviewed))
        warnings.append(
            f"MOD-BACK-001: {'mild ' if mild else ''}back flare "
            f"(level {context.symptom_level}, {context.symptom_on}); "
            + ("; ".join(parts) if parts else "no item needed a change")
        )
        flare_note = {
            "held": held,
            "reviewed_unchanged": reviewed,
            "dose": list(flare_dose),
        }
        post_flare_primary_rir = _primary_rir(items, template.primary_exercise)

    continuity_cal = None
    if context.gap_days is not None and context.gap_days >= thresholds.continuity_short_days:
        continuity_cal = continuity_calibration.compute(
            context.sets,
            short_days=thresholds.continuity_short_days,
            medium_days=thresholds.continuity_medium_days,
            long_days=thresholds.continuity_long_days,
            medium_multiplier=thresholds.continuity_medium_multiplier,
            long_multiplier=thresholds.continuity_long_multiplier,
            config=resolved.continuity,
        )
    items, gap_level, gap_warnings, load_factors = _apply_continuity(
        context, tuple(items), thresholds, prior_factors=reduction_factors,
        calibration=continuity_cal,
    )
    if gap_level == "fatigue_reduced":
        fallback_level = "fatigue_reduced"
    warnings.extend(gap_warnings)
    items, stack_warnings = _cap_automatic_load_stack(tuple(items))
    warnings.extend(stack_warnings)

    top_set_note = None
    primary_item = next(
        (item for item in items if item.exercise_id == template.primary_exercise), None
    )
    # Per-request override, else the settings-profile value, else the registry default off.
    intent = top_set_intent or resolver_cfg.top_set_mode
    if primary_item is None:
        top_set_note = {
            "status": "not_applicable",
            "reason_code": "intent_off" if intent == "off" else "blocked_by_design",
            "reason": (
                "top-set intent is off"
                if intent == "off"
                else "session has no eligible main lift"
            ),
        }
    else:
        adjustment_bump, top_set_block = _top_set_rir_bumps(
            base_primary_rir,
            post_adjustment_primary_rir,
            post_flare_primary_rir,
            primary_item.rir_target,
        )
        profile = queries.athlete_profile(conn, as_of=for_date) or {}
        # The resolver policy is only needed when the structure is actually requested.
        # Off keeps the fixed path independent of resolver configuration and avoids loading
        # a policy during synthetic-template engine tests.
        if intent == "off":
            top_set_note = {
                "status": "not_applicable",
                "reason_code": "intent_off",
                "reason": "top-set intent is off",
            }
        else:
            policy_data = resolver_policy.ResolverPolicy.load()
            top_plan = top_set_mod.plan_top_set(
                primary_item,
                settings=resolver_cfg,
                eligible_lifts=policy_data.top_set.eligible_lifts,
                primary_exercise=template.primary_exercise,
                scheme=primary_scheme,
                competition_date=profile.get("competition_date"),
                for_date=for_date,
                deload=deload_decision is not None,
                intent=intent,
                adjustment_bump=adjustment_bump,
                blocked_reason=top_set_block,
            )
            top_set_note = {
                "status": top_plan.status,
                "reason_code": top_plan.reason_code,
                "reason": top_plan.reason,
                "top_set_rir": top_plan.top_set_rir,
                "top_set_load_kg": top_plan.top_set_load,
                "backoff_load_kg": top_plan.backoff_load,
            }
            if top_plan.applied:
                replaced = top_set_mod.apply_plan(primary_item, top_plan)
                items = [
                    replaced if item.order_index == replaced.order_index else item
                    for item in items
                ]
                warnings.append(f"top set: {top_plan.reason}")
            elif intent == "required" and top_plan.status == "unsatisfied":
                warnings.append(f"top set not applied: {top_plan.reason}")


    # The volume budget is off by default and enabled only in the athlete profile. It moves
    # non-essential sets; a safety cut is skipped, not re-added (MOD-VOL-003). In drop mode the
    # volume_fill template is already target-built, so 9b is not applied again.
    if drop_applied:
        budget_note = {"enabled": True, "status": "drop", "drop": drop_plan}
        compensation_note = {"status": "disabled", "reason": "drop mode"}
    else:
        items, budget_warnings, budget_note = volume_budget_mod.apply(
            tuple(items), conn=conn, context=context, for_date=for_date,
            session_type=requested_session_type, config=budget_config,
            projected_items=projected_items, projected_sessions=projected_sessions,
        )
        warnings.extend(budget_warnings)
        items, compensation_warnings, compensation_note = _apply_compensation(
            conn, context, tuple(items), for_date=for_date,
            session_type=requested_session_type,
            template=template, thresholds=thresholds, decisions=decisions,
            budget_note=budget_note, config=budget_config,
            calibration_factors=e1rm_factors,
            projected_items=projected_items,
            projected_sessions=projected_sessions,
        )
        warnings.extend(compensation_warnings)

    items, calibration_ids, vbt_note = _attach_vbt_targets(
        conn, context, tuple(items), for_date, fallback_level,
        calibration=vbt_cal, vbt_settings=resolved.vbt,
    )

    # The under-MEV progression must not re-add a set another rule removed in this session
    # (DEC-VOLUME-33); the injury/per-lift step only changes load, so nothing is skipped here.
    items, under_warnings, under_note = _apply_under_mev(
        context, tuple(items), for_date, conn=conn, config=resolved.volume,
    )
    warnings.extend(under_warnings)
    # The injury set cap is the set-side safety lever (MOD-INJURY-001). It runs after every
    # additive volume rule so a set it removes cannot be re-added, and before the trims that
    # may still remove more. Its spillover adds an exercise, so it must precede the exposure,
    # MRV and spinal trims that have to see the new item (DEC-INJURY-11).
    items, injury_cap_warnings, injury_cap_note = _apply_injury_set_cap(
        context, tuple(items), for_date, document, injury,
        conn=conn, session_type=session_type, template=template, thresholds=thresholds,
        decisions=decisions, calibration_factors=e1rm_factors,
    )
    warnings.extend(injury_cap_warnings)
    # Off by default (DEC-EXPOSURE-02): the athlete enables the trim on the profile. It runs
    # after under-MEV so it cannot be re-added, and skips anything those two rules touched.
    profile = queries.athlete_profile(conn, as_of=for_date) or {}
    items, exposure_warnings, exposure_note = _apply_exposure_trim(
        context, tuple(items), for_date, conn=conn,
        enabled=bool(profile.get("exposure_trim_enabled")),
        skip=set(under_note.get("exercise_ids") or ()),
    )
    warnings.extend(exposure_warnings)
    items, volume_warnings, volume_note = _apply_volume_cap(
        context, tuple(items), for_date, config=resolved.volume
    )
    warnings.extend(volume_warnings)
    # Last set change before validation: the spinal cap is a veto on the week, and the
    # standard cycle sits exactly on it, so a non-essential exposure that pushes the week
    # over is removed rather than turned into a dead prescription (MOD-SPINE-001).
    items, spine_warnings, spine_note = _apply_spinal_trim(
        context, tuple(items), for_date, document
    )
    warnings.extend(spine_warnings)

    # MOD-TECH-001 is a user request, so it runs after the automatic modifiers and compares
    # with their cumulative load factor instead of multiplying on top. It must precede the
    # ramp attach, which derives warm-up loads from the final top-set load.
    technique_note = None
    if technique_throttle:
        throttle_cfg = technique_throttle_mod.TechniqueThrottleConfig.load()
        patterns = {
            item.exercise_id: str(context.entity(item.exercise_id).get("pattern") or "")
            for item in items
        }
        throttle = technique_throttle_mod.apply(
            tuple(items), patterns,
            pattern=technique_throttle_pattern, config=throttle_cfg,
        )
        if throttle["applied"]:
            items = list(throttle["items"])
            warnings.append(
                f"MOD-TECH-001: user-declared technique throttle; {throttle['reason']}; "
                "this session only"
            )
        else:
            warnings.append(f"MOD-TECH-001 not applied: {throttle['reason']}")
        technique_note = {
            key: value for key, value in throttle.items() if key != "items"
        }

    # Attach the ramp before estimating a minimum session so its warm-up cost is not hidden.
    items = warmup.attach(tuple(items), config=resolved.warmup)

    # Constraint evaluation is needed before the optional minimum-session tier: a hard veto
    # must refuse volume reduction rather than hide it behind a non-executable prescription.
    constraint_report = constraints_mod.evaluate(
        conn, [item.exercise_id for item in items], as_of=for_date
    )
    # A hard constraint on a secondary lift removes that lift, not the session. The primary
    # lift is the scheduling identity; if it is vetoed the session stays non-executable.
    omitted: list[dict[str, str]] = []
    if constraint_report.vetoes:
        keep = []
        for item in items:
            reasons = [reason for ex, reason in constraint_report.vetoes if ex == item.exercise_id]
            if reasons and item.exercise_id != template.primary_exercise:
                omitted.append({"exercise_id": item.exercise_id, "reason": reasons[0]})
            else:
                keep.append(item)
        if omitted:
            items = keep
            constraint_report = constraints_mod.evaluate(
                conn, [item.exercise_id for item in items], as_of=for_date
            )
            warnings.append(
                "CONSTRAINT_OMITTED: " + ", ".join(
                    f"{row['exercise_id']} ({row['reason']})" for row in omitted
                )
            )
    minimum_note = None
    if minimum_session:
        minimum_cfg = minimum_session_mod.MinimumSessionConfig.load()
        target = minimum_target_minutes or minimum_cfg.default_target_minutes
        pre_issues = validate_prescription(
            tuple(items), context, document, session_type, for_date
        )
        for exercise_id, reason in constraint_report.vetoes:
            pre_issues.append(f"CONSTRAINT_VETO:{exercise_id}:{reason}")
        if pre_issues:
            minimum_note = {
                "requested": True, "applied": False, "status": "unavailable",
                "reason": "prescription is not executable: " + "; ".join(pre_issues),
                "target_minutes": target,
                "include_main": minimum_include_main,
            }
            warnings.append(f"MOD-MIN-001 not applied: {minimum_note['reason']}")
        else:
            result = minimum_session_mod.apply(
                tuple(items), target_minutes=target,
                include_main=minimum_include_main, config=minimum_cfg,
            )
            if result["applied"]:
                items = list(result["items"])
                warnings.append(
                    f"MOD-MIN-001: {result['status']}; {result['reason']}; "
                    "load and RIR unchanged"
                )
            else:
                warnings.append(
                    f"MOD-MIN-001 not applied: {result['status']}; {result['reason']}"
                )
            minimum_note = {
                key: value for key, value in result.items() if key != "items"
            }

    # Deload runs after the minimum-session trim and before final validation. A planned
    # reduction must not restore work the minimum session removed (DEC-W3-02). Its load
    # factor is compared with the cumulative adjustment/continuity factor, never multiplied.
    deload_note = None
    if deload_decision is not None:
        primary = {
            item.exercise_id for item in items
            if context.entity(item.exercise_id).get("primary_compound", False)
        }
        items, deload_warning, deload_note, deload_level = deload_mod.apply_items(
            tuple(items), deload_decision, config=resolved.deload,
            # Use the item's current factor, including technique throttle. Passing only the
            # adjustment/continuity map made a normal adjustment multiply technique x deload
            # while a low adjustment skipped technique, so a harder day could end up lighter.
            prior_load_factors={
                item.exercise_id: item.load_factor for item in items
            },
            primary_compounds=primary,
        )
        if deload_warning:
            warnings.append(deload_warning)
        if deload_note is not None:
            fallback_level = deload_level

    planned_minutes = required_minutes
    time_cap_s = planned_minutes * 60
    if constraint_report.vetoes:
        time_fit_note = {
            "target_minutes": planned_minutes,
            "target_source": "athlete_profile.max_session_minutes",
            "before_minutes": minimum_session_mod.estimate_minutes(tuple(items)),
            "after_minutes": minimum_session_mod.estimate_minutes(tuple(items)),
            "applied": False,
            "target_met": False,
            "status": "unavailable",
            "reason": "a hard constraint vetoes an item in this session",
            "removed_sets": 0,
            "trimmed_accessory_sets": 0,
            "trimmed_essential_sets": 0,
            "removed_exercises": [],
            "main_lifts_preserved": True,
            "main_lift_sets_reduced": False,
        }
        if time_fit_note["before_minutes"] > planned_minutes:
            warnings.append(f"MOD-TIME-001 not applied: {time_fit_note['reason']}")
    else:
        fit = time_fit_mod.apply(tuple(items), target_minutes=planned_minutes)
        items = list(fit["items"])
        time_fit_note = {key: value for key, value in fit.items() if key != "items"}
        time_fit_note["target_source"] = "athlete_profile.max_session_minutes"
        if fit["status"] == "applied":
            removed = []
            if fit["trimmed_accessory_sets"]:
                removed.append(f"{fit['trimmed_accessory_sets']} accessory set(s)")
            if fit["trimmed_essential_sets"]:
                removed.append(f"{fit['trimmed_essential_sets']} main-lift set(s)")
            if fit["removed_exercises"]:
                removed.append(
                    "removed " + ", ".join(fit["removed_exercises"])
                )
            warning = (
                f"MOD-TIME-001: {fit['reason']}; "
                + ("removed " + " and ".join(removed) + "; " if removed else "")
                + "load and RIR unchanged"
            )
            warnings.append(warning)
        elif fit["status"] == "partial":
            warnings.append(
                f"MOD-TIME-001: {fit['reason']}; main lifts preserved, every set left is "
                "at its floor; load and RIR unchanged"
            )
        elif fit["status"] == "unavailable":
            warnings.append(f"MOD-TIME-001 not applied: {fit['reason']}")

    items, top_resize_warnings = _resize_top_set_groups(
        tuple(items), protect=resolver_cfg.top_set_protect_top_set
    )
    warnings.extend(top_resize_warnings)
    # A structured item's summary load is the back-off load, so dividing it by e1RM
    # understates the session. The stored intensity is the set-weighted mean over the final
    # groups, computed after every load and set modifier and before validation and the
    # append-only ledger (DEC-RESOLVER-18). The weekly spinal projection deliberately keeps
    # the pre-structure estimate in this package: moving it would change a safety gate and
    # needs its own measured comparison.
    items = [
        replace(item, intensity=_set_weighted_intensity(item))
        if item.set_groups else item
        for item in items
    ]
    load_stack = _load_stack(items)
    if load_stack:
        worst = load_stack[0]
        warnings.append(
            f"combined load reduction {worst['reduction_pct']:.1f}% on "
            f"{worst['exercise_id']} ({', '.join(worst['components'])}); "
            "the 20% cap covers the per-lift adjustment+continuity only, not e1RM decay or deload"
        )

    # Injury signals are context, never policy: a flaring region adds a warning naming the
    # lifts that load it, but never vetoes or edits a load (DEC-INJURY-01).
    warnings.extend(_injury_warnings(injury, tuple(items)))

    # Stored athlete state is applied deterministically: a hard constraint vetoes, a
    # suitability rating is surfaced. Unrecorded state is reported, never read as permission.
    if not constraint_report.recorded:
        warnings.append(
            "athlete state not recorded: constraints were not evaluated (they are unknown, "
            "not absent)"
        )
    warnings.extend(constraint_report.warnings)

    if session_type == minimum_session_mod.ACCESSORY_SESSION_TYPE:
        cap_cfg = minimum_session_mod.MinimumSessionConfig.load()
        capped = []
        capped_ids = []
        for item in items:
            if not item.essential and int(item.sets) > cap_cfg.accessory_max_sets:
                capped.append(replace(
                    item,
                    sets=cap_cfg.accessory_max_sets,
                    rationale_refs=tuple(item.rationale_refs) + ("MOD-MIN-001",),
                ))
                capped_ids.append(item.exercise_id)
            else:
                capped.append(item)
        if capped_ids:
            items = capped
            warnings.append(
                "MOD-MIN-001: accessory set cap applied after modifiers; "
                f"trimmed {', '.join(capped_ids)} to {cap_cfg.accessory_max_sets} set(s)"
            )

    issues = validate_prescription(tuple(items), context, document, session_type, for_date)
    for exercise_id, reason in constraint_report.vetoes:
        issues.append(f"CONSTRAINT_VETO:{exercise_id}:{reason}")

    for verdict in policy_result.unknowns:
        warnings.append(
            f"{verdict.rule_id} not assessable: missing {', '.join(verdict.missing_inputs)}"
        )

    # Advisory recent stress: visible context, never a load change (DEC-STRESS-01).
    stress = recent_stress_feature.compute(context.sets, for_date)
    warnings.extend(recent_stress_feature.advisories(
        stress, tuple(item.exercise_id for item in items)
    ))

    # The target is required from the profile. MOD-TIME-001 has already fitted the items;
    # a partial fit is the only case that can still be over target.
    estimated_minutes = minimum_session_mod.estimate_minutes(tuple(items))
    session_time = {
        "planned_minutes": planned_minutes,
        "estimated_minutes": estimated_minutes,
        "over_planned": estimated_minutes > planned_minutes,
        "configured_max_minutes": required_minutes,
        "time_fit_status": time_fit_note["status"],
    }

    spine_rule = document.rule("PRG-SPINE-001")
    span_week, spine_cost, spine_cap, _spine_mix = _week_spinal(
        spine_rule, context, tuple(items), for_date
    )
    spinal_cap = {
        "week": span_week,
        "cost": spine_cost,
        "cap": spine_cap,
        "headroom": round(spine_cap - spine_cost, 2),
        "at_cap": abs(spine_cost - spine_cap) < 1e-9,
        "over_cap": spine_cost > spine_cap,
    }

    volume_panel = None
    if budget_note.get("enabled"):
        volume_panel = volume_budget_mod.week_panel(
            conn, for_date, tuple(items), config=budget_config, session_type=session_type,
            projected_items=projected_items, projected_sessions=projected_sessions,
        )
    if deload_diagnostics is not None and deload_diagnostics.get("status") == "failed":
        failures = deload_diagnostics.get("failures") or []
        detail = "; ".join(
            str(item.get("error") or item.get("trigger") or "unknown")
            for item in failures
        ) or "the reactive trigger could not be evaluated"
        warnings.append(f"DELOAD-EVAL-FAILED: {detail}")
    return Prescription(
        for_date=for_date,
        session_type=session_type,
        fallback_level=fallback_level,
        rule_document_version=document.version,
        items=tuple(items),
        time_cap_s=time_cap_s,
        warnings=tuple(warnings),
        issues=tuple(issues),
        calibration_ids=tuple(calibration_ids),
        notes={
            # VBT now attaches a real target where the calibration is trustworthy, and says so
            # when it is not. The upgrade path (per-rep velocity loss, individual load-velocity
            # profiles) is recorded in docs/technical/features/VBT-CALIBRATION.md.
            "vbt": vbt_note,
            "recent_stress": recent_stress_feature.as_dict(stress),
            "per_lift_adjustment": lift_adjustment_feature.as_dict(lift_adjustment),
            "e1rm_calibration": {
                key: {"factor": row.correction_factor, "reason": row.correction_reason}
                for key, row in e1rm_factors.items()
            },
            "undulation_week": (
                ((int(context.block_week_index) - 1) % undulation.cycle_weeks) + 1
                if dup_plan and undulation.cycle_weeks else None
            ),
            "undulation": dict(dup_plan) if dup_plan else {},
            "gap_days": context.gap_days,
            "gap_band": _gap_band(context.gap_days, thresholds),
            "continuity_calibration": (
                continuity_cal.as_dict() if continuity_cal is not None else None
            ),
            "injury_signal": injury.as_dict(),
            "injury_set_cap": injury_cap_note,
            "policy_outcome": policy_result.outcome,
            "e1rm_window_days": thresholds.e1rm_window_days,
            "back_flare": bool(context.symptom_flare),
            "back_flare_review": flare_note,
            "same_date_session": same_date_note,
            "constraints": constraint_report.status,
            "session_type": session_type,
            "under_mev": under_note,
            "exposure_trim": exposure_note,
            "test_cadence": test_cadence.status(
                conn, for_date, config=resolved.test_cadence
            ),
            "high_intensity_exposure": exposure_status.as_dict(),
            "volume_management": volume_note,
            "volume_budget": budget_note,
            "volume_panel": volume_panel,
            "compensation": compensation_note,
            "drop": drop_plan.get("note") if drop_applied else None,
            "drop_confirmed": bool(drop_confirmed),
            "minimum_session": minimum_note,
            "time_fit": time_fit_note,
            "top_set": top_set_note,
            "technique_throttle": technique_note,
            "load_stack": load_stack,
        "session_time": session_time,
        "spinal_cap": spinal_cap,
        "spinal_trim": spine_note,
        **({"deload": deload_note} if deload_note is not None else {}),
        **(
            {"deload_evaluation": dict(deload_diagnostics)}
            if deload_diagnostics is not None else {}
        ),
            "selection": {
                "requested": bool(apply_selection),
                "applied": any(row.get("applied") for row in selection_notes),
                "slots": selection_notes,
            },
        },
    )


# Lifts whose velocity signal is not trustworthy enough to prescribe from (docs/technical/features/VBT-EVIDENCE.md).
# Empty: the owner rejected the earlier hex-bar exclusion, so the trap bar is now eligible for a
# target like every other calibrated lift. The hook stays so a future exclusion is one edit here
# instead of a change to _attach_vbt_targets, and the plan note still reports anything withheld.
VBT_UNRELIABLE: set[str] = set()
QUALITY_STOP_DEFAULT = (
    "Maximal intent; full recovery; stop when jump height or quality drops"
)




def _reset_weeks(conn, for_date: str, weeks: int) -> tuple[int, ...]:
    """ISO weeks to reset the under-MEV clock: declared breaks/deloads in the window."""
    end = pd.Timestamp(for_date)
    current = end.normalize() - pd.Timedelta(days=end.weekday())
    start = current - pd.Timedelta(weeks=max(1, weeks) - 1)
    breaks = queries.declared_breaks(conn)
    cancelled = {
        int(row["cancels_break_id"]) for row in breaks
        if row.get("cancels_break_id") is not None
    }
    out: set[int] = set()
    for row in breaks:
        if row.get("cancels_break_id") is not None:
            continue
        if int(row["break_id"]) in cancelled:
            continue
        begins = max(start, pd.Timestamp(str(row["starts_on"])))
        finish = min(end, pd.Timestamp(str(row["ends_on"])))
        if finish < begins:
            continue
        cursor = begins.normalize() - pd.Timedelta(days=begins.weekday())
        while cursor <= finish:
            out.add(int(cursor.isocalendar().week))
            cursor += pd.Timedelta(days=7)
    return tuple(sorted(out))

def _apply_under_mev(
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    for_date: str,
    *,
    conn=None,
    config: volume_feature.VolumeConfig | None = None,
    skip: Collection[str] = (),
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...], dict]:
    """Add one accessory set to a pattern that has been below MEV for the configured window.

    Main lifts are intentionally excluded: this is a small accessory progression, not a
    licence to raise the primary strength dose. The MRV cap runs afterwards and can still
    remove a set if the result would exceed the ceiling.

    `skip` names items a safety modifier already reduced this session. An earlier set cut is
    a recovery valve, so the progression must not undo it (DEC-VOLUME-33); the pattern stays
    under target for that week instead.
    """
    cfg = config or volume_feature.VolumeConfig.load()
    if not cfg.under_mev_enabled or not cfg.landmarks:
        return items, (), {"applied": False}
    # A plan on a date with a recorded session is a revision: the date's work is what the
    # plan replaces, so it must not count as completed accessory volume (DEC-VOLUME-32).
    report = volume_feature.compute(
        context.prior_to(for_date).sets, on_date=for_date,
        config=replace(cfg, window_weeks=cfg.under_mev_weeks),
        reset_weeks=_reset_weeks(conn, for_date, cfg.under_mev_weeks) if conn else (),
    )
    # Status is judged on the landmark group, so the key to act on is the group, not the
    # raw pattern a row happens to name (DEC-VOLUME-05).
    under = {
        str(row.get("group") or volume_feature.volume_target_key(row["pattern"]))
        for row in report["patterns"] if row["status"] == "under"
    }
    if not under:
        return items, (), {"applied": False}
    out = list(items)
    changed: list[str] = []
    changed_ids: list[str] = []
    for key in sorted(under):
        indexes = [
            i for i, item in enumerate(out)
            if not item.essential
            and item.exercise_id
            and item.exercise_id not in skip
            and volume_feature.volume_target_key(
                context.entity(item.exercise_id).get("pattern") or ""
            ) == key
        ]
        if not indexes:
            continue
        index = indexes[0]
        item = out[index]
        add = min(cfg.under_mev_add_sets, cfg.under_mev_max_sets - item.sets)
        if add <= 0:
            continue
        out[index] = replace(
            item,
            sets=item.sets + add,
            rationale_refs=item.rationale_refs + ("MOD-VOL-002",),
        )
        changed.append(f"{key}:{item.exercise_id}+{add}")
        changed_ids.append(item.exercise_id)
    if not changed:
        return tuple(out), (), {"applied": False}
    warning = (
        "MOD-VOL-002: under-MEV accessory progression: " + ", ".join(changed)
    )
    return tuple(out), (warning,), {
        "applied": True, "changes": changed, "exercise_ids": changed_ids,
    }


def _resize_top_set_groups(
    items: tuple[PrescriptionItem, ...], *, protect: bool = True
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...]]:
    """Keep the internal top-set/back-off groups consistent after later set modifiers.

    The top set is protected: volume, minimum-session and safety set cuts reduce the back-off
    group first. If only one set remains, the top set is retained alone rather than silently
    turning the structure into a straight set. The roles are the engine build-time tags, never
    serialized (DEC-RESOLVER-18).
    """
    out: list[PrescriptionItem] = []
    warnings: list[str] = []
    for item in items:
        groups = item.set_groups
        top = next((group for group in groups if group.role == top_set_mod.TOP_SET), None)
        if top is None:
            out.append(item)
            continue
        if item.sets < 2:
            if not protect:
                # The setting explicitly allows a later trim to remove the protected top
                # set; keep the exercise as a straight set rather than a stale role.
                out.append(replace(item, set_groups=()))
                continue
            if item.load_kg != top.load_kg or item.rir_target != top.rir_target:
                warnings.append(
                    f"top set for {item.exercise_id}: only one set remains; kept the top set"
                )
            out.append(replace(
                item, sets=1, set_groups=(top,), load_kg=top.load_kg,
                rir_target=top.rir_target,
            ))
            continue
        backoff = next(
            (group for group in groups if group.role == top_set_mod.BACK_OFF), None
        )
        if backoff is None:
            out.append(item)
            continue
        if backoff.sets != item.sets - 1:
            out.append(replace(
                item,
                set_groups=(top, replace(backoff, sets=item.sets - 1)),
            ))
            continue
        out.append(item)
    return tuple(out), tuple(warnings)


def _set_weighted_intensity(item: PrescriptionItem) -> float | None:
    """Mean working-set intensity as a fraction of e1RM, weighted by planned sets.

    The item-level summary load is the back-off load for a structured item, so the summary
    ratio understates the session. Each group is weighted by its own set count. A missing
    e1RM or an unusable group load leaves the value unknown rather than guessed.
    """
    e1rm = item.e1rm_kg
    if e1rm in (None, 0):
        return None
    total_sets = 0
    weighted_load = 0.0
    for group in item.set_groups:
        if group.load_kg is None or int(group.sets) < 1:
            return None
        total_sets += int(group.sets)
        weighted_load += float(group.load_kg) * int(group.sets)
    if total_sets < 1:
        return None
    return weighted_load / total_sets / float(e1rm)


def _apply_volume_cap(
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    for_date: str,
    *,
    config: volume_feature.VolumeConfig | None = None,
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...], dict]:
    """Trim non-essential sets when a pattern would exceed its configured MRV.

    The cap is deliberately one-directional: under-MEV is reported by the volume ledger but is
    never auto-filled. The MRV landmark is a coaching heuristic, not a measured individual
    threshold, so only accessories are trimmed; an essential item is never silently cut.
    """
    cfg = config or volume_feature.VolumeConfig.load()
    if not cfg.apply_mrv_cap or cfg.landmarks is None:
        return items, (), {"applied": False, "reason": "cap disabled"}

    cutoff = pd.Timestamp(for_date) - pd.Timedelta(days=7)
    # A plan on a date with a recorded session is a revision: that date's work is what the
    # plan replaces, not an addition to it (DEC-VOLUME-30).
    prior = context.prior_to(for_date).sets
    if not prior.empty and "is_working_set" in prior:
        prior = prior[prior["is_working_set"].astype(bool)]
        prior = prior[(prior["date"] > cutoff) & (prior["date"] <= pd.Timestamp(for_date))]
    prior_counts: dict[str, int] = {}
    if not prior.empty:
        for exercise_id in prior["exercise_id"].astype(str).unique():
            pattern = context.entity(exercise_id).get("pattern")
            key = volume_feature.volume_target_key(pattern) if pattern else None
            if key:
                count = int((prior["exercise_id"].astype(str) == exercise_id).sum())
                prior_counts[key] = prior_counts.get(key, 0) + count

    proposed: dict[str, list[int]] = {}
    for index, item in enumerate(items):
        pattern = context.entity(item.exercise_id).get("pattern")
        key = volume_feature.volume_target_key(pattern) if pattern else None
        if key:
            proposed.setdefault(key, []).append(index)

    warnings: list[str] = []
    changed: dict[int, int] = {}
    for key, indexes in proposed.items():
        landmark = cfg.landmarks.get(key)
        if landmark is None:
            continue
        mrv = landmark[3]
        total = prior_counts.get(key, 0) + sum(items[i].sets for i in indexes)
        if total <= mrv:
            continue
        for index in indexes:
            if items[index].essential:
                continue
            if total <= mrv:
                break
            item = items[index]
            cut = min(item.sets - 1, total - mrv)
            if cut > 0:
                changed[index] = item.sets - cut
                total -= cut
        if total > mrv:
            warnings.append(
                f"volume: {key} would reach {total:g} hard sets in 7 days, above MRV "
                f"{mrv:g}; no non-essential sets left to trim"
            )

    out: list[PrescriptionItem] = []
    for index, item in enumerate(items):
        if index not in changed:
            out.append(item)
            continue
        out.append(replace(
            item,
            sets=changed[index],
            rationale_refs=item.rationale_refs + ("MOD-VOL-001",),
        ))
    if changed:
        warnings.append(
            "MOD-VOL-001: trimmed non-essential sets to stay at or below the configured MRV"
        )
    return tuple(out), tuple(warnings), {
        "applied": bool(changed),
        "reductions": {items[i].exercise_id: items[i].sets - sets
                       for i, sets in changed.items()},
        "warning_count": len(warnings),
    }


def _week_spinal(
    rule,
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    for_date: str,
) -> tuple[str, float, float, dict[str, int]]:
    """Projected spinal cost for the session's ISO week, with its composition.

    The proposed session is costed by the same function that judges performed work
    (PRG-SPINE-001's exposure function), so the engine cannot disagree with the predicate
    about what the week costs. That is the whole reason MOD-SPINE-001 can exist: it trims
    against the rule's own arithmetic rather than a second implementation of it.
    """
    week = registry.iso_week(for_date)
    proposed = [
        (for_date, item.exercise_id, for_date, item.sets, item.intensity)
        for item in items
    ]
    plan_context = context.prior_to(for_date)
    entry = registry.weekly_spinal_costs(rule, plan_context, proposed).get(week, {})
    mix = {str(ex): int(n) for ex, n in (entry.get("exercises") or {}).items()}
    return (
        week,
        float(entry.get("cost", 0.0)),
        float(context.spinal_cap if context.spinal_cap is not None
              else rule.params.get("cap", 3)),
        mix,
    )


def _apply_spinal_trim(
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    for_date: str,
    document,
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...], dict]:
    """Drop non-essential spinal work when the proposed session would exceed the weekly cap.

    PRG-SPINE-001 vetoes a *week*, and the standard cycle is designed to sit exactly on the
    cap (docs/archive/audits/W9-SPINAL-CAP.md), so one extra exposure is enough to make an otherwise good
    prescription non-executable. This is the same one-directional remedy the MRV cap uses:
    remove only non-essential high-fatigue spinal work, never an essential lift, and only
    while the removal actually reduces the week's cost. If the overage comes from essential
    work the veto stands and `validate_prescription` names the exposures that compose it.
    """
    rule = document.rule("PRG-SPINE-001")
    week, cost, cap, _mix = _week_spinal(rule, context, items, for_date)
    base = {"week": week, "cost": cost, "cap": cap}
    if cost <= cap:
        return items, (), {"applied": False, **base}

    excluded = {str(p) for p in (rule.params.get("excluded_patterns") or ())}
    costs = dict(rule.params.get("costs") or {})
    costs.update(dict(context.spinal_costs or {}))
    candidates: list[tuple[float, int, int]] = []
    for index, item in enumerate(items):
        if item.essential:
            continue
        entity = context.entity(item.exercise_id)
        if not entity.get("high_fatigue_spinal", False):
            continue
        if str(entity.get("pattern")) in excluded:
            continue
        exercise_cost = costs.get(item.exercise_id, entity.get("spinal_cost"))
        if exercise_cost is None:
            continue
        # Cheapest exposure first, then the item with the most sets: that saves the most
        # work per unit of spinal cost removed.
        candidates.append((float(exercise_cost), -int(item.sets), index))
    if not candidates:
        return items, (), {"applied": False, "reason": "no non-essential spinal work", **base}

    kept = list(range(len(items)))
    removed: list[str] = []
    current = cost
    for _cost, _neg_sets, index in sorted(candidates):
        if current <= cap:
            break
        trial = [i for i in kept if i != index]
        trial_cost = _week_spinal(rule, context, [items[i] for i in trial], for_date)[1]
        if trial_cost < current:
            kept = trial
            removed.append(items[index].exercise_id)
            current = trial_cost
    if not removed:
        # The overage is carried by essential lifts: removing an accessory cannot fix it, so
        # the veto must stand rather than silently delete unrelated work.
        return items, (), {
            "applied": False,
            "reason": "overage comes from essential lifts",
            **base,
        }
    # order_index is positional in models.Prescription.item(), so renumber after a removal.
    out = tuple(replace(items[i], order_index=position) for position, i in enumerate(kept))
    warning = (
        "MOD-SPINE-001: removed " + ", ".join(removed)
        + f" to keep the week within the spinal cap (cost {cost:g} -> {current:g}, cap {cap:g})"
    )
    return out, (warning,), {
        "applied": True,
        "week": week,
        "cap": cap,
        "removed": removed,
        "cost_before": cost,
        "cost_after": current,
    }


def _injury_set_cap_params(document) -> tuple[int, int] | None:
    """MOD-INJURY-001's (main-lift, accessory) working-set caps, or None when absent.

    The constitution is the only place a hard constraint may be declared, so the thresholds
    are read from the modifier rather than duplicated in Python. A document without the
    modifier disables the cap: an older constitution must not silently inherit a new number.
    """
    for modifier in document.modifiers:
        if str(modifier.get("id")) != INJURY_SET_CAP_MODIFIER:
            continue
        params = modifier.get("params") or {}
        main_cap = int(params.get("main_lift", 0))
        accessory_cap = int(params.get("accessory", 0))
        if main_cap < 1 or accessory_cap < 1:
            raise ValueError(
                f"{INJURY_SET_CAP_MODIFIER}: main_lift and accessory must be >= 1; "
                f"got {main_cap} and {accessory_cap}"
            )
        return main_cap, accessory_cap
    return None


def _apply_injury_set_cap(
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    for_date: str,
    document,
    signal: injury_signal_mod.InjurySignal,
    *,
    conn=None,
    session_type: str | None = None,
    template=None,
    thresholds=None,
    decisions=None,
    calibration_factors=None,
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...], dict]:
    """Cap working sets on lifts that load an active non-back injury region.

    The load ceiling (DEC-INJURY-04) shortens a lift's load and raises its RIR; it never limits
    how many sets are done. That left the volume budget and under-MEV free to stack seven sets
    on a lift whose region was flaring. This is the set-side lever: for an active region, any
    exercise its exposure map links is capped at the configured main-lift or accessory number of
    working sets (DEC-INJURY-11).

    The capped item's excess accessory volume is *not thrown away*: it moves to another
    eligible exercise in the same movement pattern (a row becomes two rows), because the weekly
    budget wanted the volume and only the per-exercise dose is unsafe. If no other exercise is
    available the excess is dropped and the warning says so. A capped main lift is never split;
    its overage is dropped, because the main lift is the session's identity.

    It runs after the additive volume rules, because it is a veto rather than an allocation: a
    set the cap removes must not be re-added by MOD-VOL-002/003, and the later exposure, MRV,
    spinal, minimum-session, deload and time-fit steps may still remove more. The later
    `_resize_top_set_groups` reconciles a structured item's back-off group to the new total.
    The low back is skipped on purpose: MOD-BACK-001 owns that flare, and a second set-side
    response would double-handle it (the same reason the load ceiling skips it).

    Monitored regions contribute nothing, matching the load ceiling: only a live flare caps.
    Nothing here changes load, reps or RIR, and sets are only ever reduced.
    """
    caps = _injury_set_cap_params(document)
    if caps is None:
        return items, (), {
            "enabled": False,
            "reason": f"{INJURY_SET_CAP_MODIFIER} is not in the constitution",
        }
    main_cap, accessory_cap = caps

    # exercise id / `pattern:<family>` slug -> the region that makes it capped. First active
    # region wins, which is deterministic because the signal preserves configuration order.
    limits: dict[str, str] = {}
    for region in signal.regions:
        if region.status != injury_signal_mod.STATUS_ACTIVE:
            continue
        if region.region == "low_back":
            continue
        for linked in region.linked_exercises:
            limits.setdefault(str(linked), region.region)

    out = list(items)
    capped: list[dict[str, Any]] = []
    spilled: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    warnings: list[str] = []
    can_spill = (
        conn is not None and session_type is not None and template is not None
        and thresholds is not None
    )
    for index, item in enumerate(tuple(items)):
        pattern = context.entity(item.exercise_id).get("pattern")
        keys = [item.exercise_id]
        if pattern:
            keys.append(f"pattern:{pattern}")
        region = next((limits[key] for key in keys if key in limits), None)
        if region is None:
            continue
        cap = main_cap if item.essential else accessory_cap
        if int(item.sets) <= cap:
            continue
        excess = int(item.sets) - cap
        out[index] = replace(
            item,
            sets=cap,
            rationale_refs=tuple(item.rationale_refs) + (INJURY_SET_CAP_MODIFIER,),
        )
        kind = "main lift" if item.essential else "accessory"
        capped.append({
            "exercise_id": item.exercise_id,
            "region": region,
            "kind": kind,
            "sets_before": int(item.sets),
            "sets_after": cap,
        })
        warnings.append(
            f"{INJURY_SET_CAP_MODIFIER}: {region.replace('_', ' ')} is active; "
            f"{item.exercise_id} capped at {cap} set(s) ({kind})"
        )
        if item.essential:
            # The main lift is the session's identity; splitting it is not a substitution.
            dropped.append({
                "exercise_id": item.exercise_id, "region": region, "sets": excess,
                "reason": "main-lift overage is not moved",
            })
            warnings.append(
                f"{INJURY_SET_CAP_MODIFIER}: {item.exercise_id} is a main lift; its {excess} "
                "over-cap set(s) are removed, not moved to another exercise"
            )
            continue
        if not can_spill:
            dropped.append({
                "exercise_id": item.exercise_id, "region": region, "sets": excess,
                "reason": "no build context",
            })
            warnings.append(
                f"{INJURY_SET_CAP_MODIFIER}: no build context to move {excess} set(s) from "
                f"{item.exercise_id}; stopped at {cap}"
            )
            continue
        moved, leftover, spill_warnings = _spill_injury_sets(
            conn, context, out, item, excess, accessory_cap, for_date, session_type,
            template, thresholds, decisions, calibration_factors, signal,
        )
        warnings.extend(spill_warnings)
        spilled.extend(moved)
        if leftover:
            pattern_key = volume_budget_mod.pattern_key(item.exercise_id) or "matching"
            dropped.append({
                "exercise_id": item.exercise_id, "region": region, "sets": leftover,
                "reason": "no other eligible exercise in the pattern",
            })
            warnings.append(
                f"{INJURY_SET_CAP_MODIFIER}: no other eligible {pattern_key} exercise to take "
                f"{leftover} set(s) from {item.exercise_id}; stopped at {cap}"
            )

    return tuple(out), tuple(warnings), {
        "enabled": True,
        "main_lift": main_cap,
        "accessory": accessory_cap,
        "applied": bool(capped),
        "capped": capped,
        "spilled": spilled,
        "dropped": dropped,
    }


def _spill_injury_sets(
    conn,
    context: RuleContext,
    out: list[PrescriptionItem],
    source: PrescriptionItem,
    excess: int,
    cap: int,
    for_date: str,
    session_type: str,
    template,
    thresholds,
    decisions,
    calibration_factors,
    signal: injury_signal_mod.InjurySignal,
) -> tuple[list[dict[str, Any]], int, tuple[str, ...]]:
    """Move capped accessory volume to another eligible exercise in the same pattern.

    The weekly budget asked for the sets; only the per-exercise dose is unsafe. Candidates come
    from the resolver's candidate catalogue for the session type, so the ordering is the same
    blueprint the selector uses, then filtered by the hard rules: same volume pattern, not
    already in the session, not excluded by an active injury, not vetoed by a stored constraint
    or suitability rating, and solvable to a real load (an unknown load is refused, never
    guessed). The new item inherits the source item's final reps/RIR and rest, so the flare's
    effort response carries over without applying the injury ceiling a second time.

    Returns (spills, leftover, warnings). `leftover` is the volume no candidate could take;
    the caller reports it and stops at the cap (DEC-INJURY-11).
    """
    key = volume_budget_mod.pattern_key(source.exercise_id)
    if key is None:
        return [], excess, ()
    present = {row.exercise_id for row in out}
    excluded = injury_signal_mod.excluded_exercises(signal)
    try:
        catalogue = resolver_policy.load_candidate_catalogue(
            resolver_policy.ResolverPolicy.load()
        )
    except Exception:
        # The catalogue is a best-effort source for a *relocation*; the cap itself already
        # holds, so a broken selection file must not turn a safety ceiling into a crash.
        return [], excess, ()
    order: list[str] = []
    for slot_ids in (catalogue.get(session_type) or {}).values():
        for exercise_id in slot_ids:
            if exercise_id not in order:
                order.append(exercise_id)
    candidates = [
        exercise_id for exercise_id in order
        if exercise_id != source.exercise_id
        and exercise_id not in present
        and exercise_id not in excluded
        and volume_budget_mod.pattern_key(exercise_id) == key
    ]
    if not candidates:
        return [], excess, ()
    vetoed = set(constraints_mod.evaluate(conn, candidates, as_of=for_date).vetoed_ids)
    suitability = queries.exercise_suitability(conn, as_of=for_date)
    moved: list[dict[str, Any]] = []
    warnings: list[str] = []
    remaining = excess
    for exercise_id in candidates:
        if remaining <= 0:
            break
        if exercise_id in vetoed:
            continue
        rating = suitability.get(exercise_id)
        if rating is not None:
            flags = suitability_values(rating)
            if not flags["can_do"] or not flags["will_do"] or flags["feels_bad"]:
                continue
        sets = min(remaining, cap)
        slot = templates.Slot(
            id=f"injury_spill:{exercise_id}",
            sets=sets,
            reps_low=int(source.reps_low),
            reps_high=int(source.reps_high),
            rir_low=source.rir_target,
            rir_high=source.rir_target,
            rest_s=source.rest_s,
            essential=False,
            load_source="double_progression",
            exercise=exercise_id,
        )
        new_item, build_warnings = build_item(
            conn, context, slot, len(out), thresholds, for_date, decisions, template,
            calibration_factors=calibration_factors, exercise_id=exercise_id,
        )
        if new_item.load_kg is None or new_item.unknown_load_reason is not None:
            # A manual e1RM can satisfy a lift with no working history; otherwise refuse it.
            retry_slot = replace(slot, load_source="e1rm")
            retry, retry_warnings = build_item(
                conn, context, retry_slot, len(out), thresholds, for_date, decisions,
                template, calibration_factors=calibration_factors,
                exercise_id=exercise_id,
            )
            if retry.load_kg is None or retry.unknown_load_reason is not None:
                continue
            new_item = retry
            build_warnings = tuple(build_warnings) + tuple(retry_warnings)
        # The new item inherits the source's final effort target, so the flare's RIR bump is
        # already in it. Applying the injury ceiling again here would double-apply it.
        new_item = replace(
            new_item,
            rationale_refs=tuple(new_item.rationale_refs) + (INJURY_SET_CAP_MODIFIER,),
        )
        out.append(new_item)
        present.add(exercise_id)
        warnings.extend(build_warnings)
        warnings.append(
            f"{INJURY_SET_CAP_MODIFIER}: {sets} set(s) of {key} moved from "
            f"{source.exercise_id} to {exercise_id} (cap {cap})"
        )
        moved.append({
            "exercise_id": exercise_id, "from": source.exercise_id, "sets": sets,
            "pattern": key,
        })
        remaining -= sets
    return moved, remaining, tuple(warnings)


def _injury_warnings(signal: injury_signal_mod.InjurySignal,
                     items: tuple[PrescriptionItem, ...]) -> list[str]:
    """Name the prescribed lifts that load a flaring or monitored region.

    Low back is excluded because MOD-BACK-001 already reports it; naming it twice would bury
    the modifier's own warning. Advisory only — it never vetoes or edits a load. A monitored
    region says the load is unchanged on purpose: monitoring lost its ceiling, so the warning
    is the only place it stays visible (DEC-INJURY-04 amendment).
    """
    warnings: list[str] = []
    for region in signal.regions:
        if region.region == "low_back":
            continue
        if region.status not in (
            injury_signal_mod.STATUS_ACTIVE, injury_signal_mod.STATUS_MONITORING,
        ):
            continue
        hits = sorted({
            item.exercise_id for item in items
            if item.exercise_id in region.linked_exercises
        })
        if not hits:
            continue
        if region.status == injury_signal_mod.STATUS_ACTIVE:
            warnings.append(
                f"injury signal: {region.label} is flaring; this session loads it via "
                f"{', '.join(hits)} (advisory; the athlete decides)"
            )
        else:
            warnings.append(
                f"injury signal: {region.label} is being monitored; this session loads it "
                f"via {', '.join(hits)} — load unchanged (advisory)"
            )
    return warnings


def _apply_injury_and_lift(
    conn,
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    for_date: str,
    injury,
    *,
    calibration: vbt_calibration.CalibrationResult | None = None,
) -> tuple[tuple[PrescriptionItem, ...], str, tuple[str, ...], dict[str, float],
           dict[str, lift_adjustment_feature.LiftAdjustment]]:
    """Apply the injury ceiling and the per-lift adjustment.

    The ceiling is the only remaining load cap. The removed readiness factor, the sleep/energy
    floor and the set valve are gone; the per-lift prior can take one step down.
    """
    lift_scores = lift_adjustment_feature.compute(
        context.sets,
        [item.exercise_id for item in items],
        for_date,
        calibration=calibration,
    )
    prepared: dict[str, tuple[float, float, int, float]] = {}
    for item in items:
        entity = (context.entities or {}).get(item.exercise_id, {})
        ceiling = load_guard.injury_ceiling(
            conn, for_date, item.exercise_id, entity, signal=injury
        )
        score = min(1.0, ceiling)
        factor, rir_bump = load_guard.factor_for(score)
        prepared[item.exercise_id] = (score, factor, rir_bump, ceiling)

    out: list[PrescriptionItem] = []
    reduced = False
    capped = False
    lift_reduced: list[str] = []
    factors: dict[str, float] = {}
    for item in items:
        _score, factor, rir_bump, ceiling = prepared[item.exercise_id]
        lift_ref: str | None = None
        if ceiling < 1.0:
            capped = True
        lift = lift_scores.get(item.exercise_id)
        if lift is not None and lift.triggered:
            previous = factor
            factor, rir_bump = load_guard.step_down(factor, rir_bump)
            if factor < previous:
                lift_reduced.append(item.exercise_id)
                lift_ref = f"per_lift_adjustment:{lift.adjustment:+.3f}"
        factors[item.exercise_id] = factor
        if factor >= 1.0 and rir_bump == 0:
            out.append(item)
            continue
        reduced = True
        refs = item.rationale_refs
        if ceiling < 1.0:
            refs += (f"injury_ceiling:{ceiling:.2f}",)
        if lift_ref is not None:
            refs += (lift_ref,)
        new_rir = (
            item.rir_target
            if item.effort_model == "quality" or item.rir_target is None
            else min(4, item.rir_target + rir_bump)
        )
        new_load = item.load_kg
        if new_load is not None:
            if (
                rir_bump > 0
                and new_rir is not None
                and item.rir_target is not None
                and new_load > 0
                and item.load_basis != "bodyweight_total"
            ):
                base_e1rm = e1rm_mod.epley_rir_adjusted(
                    float(new_load), int(item.reps_low), int(item.rir_target)
                )
                solved = loads.solve_load(
                    base_e1rm * factor,
                    int(item.reps_low),
                    int(new_rir),
                    item.rounding_increment_kg,
                )
                new_load = (
                    solved if solved > 0
                    else loads.round_down(new_load * factor, item.rounding_increment_kg)
                )
            else:
                new_load = loads.round_down(
                    new_load * factor, item.rounding_increment_kg
                )
        out.append(replace(
            item,
            load_kg=new_load,
            rir_target=new_rir,
            rationale_refs=refs,
            load_factor=item.load_factor * factor,
        ))
    warnings: list[str] = []
    if reduced:
        pieces: list[str] = []
        if capped:
            pieces.append("injury ceiling applied")
        if lift_reduced:
            pieces.append("per-lift adjustment applied: " + ", ".join(lift_reduced))
        warnings.append("automatic load adjustment: " + "; ".join(pieces))
    return (tuple(out), ("fatigue_reduced" if reduced else "full"), tuple(warnings),
            factors, lift_scores)


def _load_stack(items: tuple[PrescriptionItem, ...]) -> list[dict]:
    """Items whose cumulative load factor is below 0.80, with the visible components."""
    labels = (
        ("MOD-E1RM-DECAY-001", "e1RM decay"),
        ("injury_ceiling", "injury ceiling"),
        ("per_lift_adjustment", "per-lift adjustment"),
        ("MOD-GAP-001", "continuity"),
        ("MOD-DELOAD-001", "deload"),
        ("MOD-TECH-001", "technique throttle"),
    )
    rows = []
    for item in items:
        if item.load_kg in (None, 0) or item.load_factor > 0.80 + 1e-9:
            continue
        components = [
            label for ref, label in labels if ref in item.rationale_refs
        ] or ["load modifiers"]
        rows.append({
            "exercise_id": item.exercise_id,
            "factor": round(item.load_factor, 4),
            "reduction_pct": round((1.0 - item.load_factor) * 100, 1),
            "components": components,
        })
    return sorted(rows, key=lambda row: (row["factor"], row["exercise_id"]))


def _cap_automatic_load_stack(
    items: tuple[PrescriptionItem, ...], *, floor: float = 0.80,
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...]]:
    """Keep automatic load reductions (decay/adjustment/continuity) at or above the floor.

    Deload and the explicit technique throttle run later, so a planned reduction can still go
    below this floor. This prevents the automatic stack from silently exceeding the 20% guard.
    """
    out: list[PrescriptionItem] = []
    warnings: list[str] = []
    dropped: list[str] = []
    for item in items:
        if (
            item.load_kg is None
            or item.load_kg <= 0
            or item.load_factor >= floor - 1e-9
        ):
            out.append(item)
            continue
        target = item.load_kg / item.load_factor * floor
        new_load = loads.round_down(target, item.rounding_increment_kg)
        out.append(replace(
            item,
            load_kg=new_load,
            load_factor=floor,
            rationale_refs=item.rationale_refs + ("automatic_load_cap",),
        ))
        dropped.append(item.exercise_id)
    if dropped:
        warnings.append(
            "automatic load stack capped at 20% reduction: " + ", ".join(dropped)
        )
    return tuple(out), tuple(warnings)

def _gap_band(gap_days: int | None, thresholds: config_mod.Thresholds) -> str | None:
    if gap_days is None or gap_days < thresholds.continuity_short_days:
        return None
    if gap_days >= thresholds.continuity_long_days:
        return "long"
    if gap_days >= thresholds.continuity_medium_days:
        return "medium"
    return "short"


def _apply_continuity(
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    thresholds: config_mod.Thresholds,
    *,
    prior_factors: Mapping[str, float] | None = None,
    calibration: continuity_calibration.Calibration | None = None,
) -> tuple[tuple[PrescriptionItem, ...], str, tuple[str, ...], dict[str, float]]:
    """Return-to-training adjustment after a gap (DEC-CONTINUITY-01).

    The gap is detected from stored history; a declared break is optional. Short gaps add one
    RIR only. From 28 days the load is reduced and the same RIR bump applied; from 56 days the
    reduction is larger and the context has already stepped the ramp back one stage.
    Bodyweight work cannot shed load, so it loses a set instead.
    """
    band = _gap_band(context.gap_days, thresholds)
    if band is None:
        return items, "full", (), dict(prior_factors or {})

    if band == "long":
        multiplier = thresholds.continuity_long_multiplier
    elif band == "medium":
        multiplier = thresholds.continuity_medium_multiplier
    else:
        multiplier = 1.0
    fixed_multiplier = multiplier
    calibrated = False
    if calibration is not None:
        estimate = calibration.bands.get(band)
        if estimate is not None and estimate.applied:
            multiplier = estimate.factor
            calibrated = True
    bump = thresholds.continuity_rir_bump
    prior_factors = prior_factors or {}
    capped = False
    out: list[PrescriptionItem] = []
    factors_out = dict(prior_factors or {})
    for item in items:
        refs = item.rationale_refs + ("MOD-GAP-001",)
        rir = (
            item.rir_target
            if item.effort_model == "quality" or item.rir_target is None
            else min(4, item.rir_target + bump)
        )
        if multiplier < 1.0 and item.load_kg is not None and item.load_kg > 0:
            prior = prior_factors.get(item.exercise_id, 1.0)
            applied = multiplier
            if prior * multiplier < 0.80:
                # The per-lift adjustment is already on the item; do not let the pair exceed the
                # 20% combined cap. If the adjustment alone is beyond it, add nothing further.
                applied = min(1.0, 0.80 / prior)
                capped = capped or applied > multiplier
            factors_out[item.exercise_id] = prior * applied
            out.append(replace(
                item,
                load_kg=loads.round_down(
                    item.load_kg * applied, item.rounding_increment_kg
                ),
                rir_target=rir,
                rationale_refs=refs,
                load_factor=item.load_factor * applied,
            ))
        elif multiplier < 1.0 and item.load_basis == "bodyweight_total":
            # Bodyweight work cannot shed load, so it loses a set instead. The factor still
            # comes from the same adjustment+continuity budget and must be bound here: a
            # bodyweight item can be the first one in the loop (box jump), and reading
            # `applied` from the branch above left it unbound (DEC-W3-02).
            prior = prior_factors.get(item.exercise_id, 1.0)
            applied = multiplier
            if prior * multiplier < 0.80:
                applied = min(1.0, 0.80 / prior)
                capped = capped or applied > multiplier
            factors_out[item.exercise_id] = prior * applied
            out.append(replace(
                item,
                sets=max(1, item.sets - 1),
                rir_target=rir,
                rationale_refs=refs,
                load_factor=item.load_factor * applied,
            ))
        else:
            out.append(replace(item, rir_target=rir, rationale_refs=refs))

    calibration_note = ""
    if calibrated:
        calibration_note = (
            f"; calibrated factor {multiplier:.3f} from "
            f"{calibration.bands[band].n} returns (fixed {fixed_multiplier:.2f})"
        )
    warnings = (
        f"MOD-GAP-001: {context.gap_days}-day gap; prescription amended "
        f"({'load reduced, ' if multiplier < 1 else ''}one extra RIR"
        f"{'; combined adjustment+continuity capped at 20%' if capped else ''}"
        f"{calibration_note})",
    )
    return (tuple(out), "fatigue_reduced" if multiplier < 1 else "full", warnings,
            factors_out)


def _target_values(target, item) -> tuple[float, float | None, float | None, str]:
    """The target at the item's prescribed load and RIR, or the median band as fallback.

    A load-conditioned target is only issued inside the fitted load range. Outside it the
    line would be an extrapolation, so the historical median band is used instead and the
    provenance says `median`.
    """
    # Say when the flat median came from outside the target RIR band: it is then a number for
    # a different effort, not an equally trustworthy 2-3 target.
    fallback_basis = (
        "median" if getattr(target, "median_rir_matched", True) else "median_off_band"
    )
    fallback = (target.velocity_median, target.velocity_low, target.velocity_high, fallback_basis)
    method = str(target.fit_method or "median")
    if method not in ("line", "pooled"):
        return fallback
    if target.velocity_slope is None or target.velocity_intercept is None or item.load_kg is None:
        return fallback
    load = float(item.load_kg)
    reps = int(target.rep_count)
    rir = item.rir_target if item.rir_target is not None else sum(target.rir_band) / 2
    if not 0 <= float(rir) <= 4:
        return fallback
    value = (
        float(target.velocity_intercept)
        + float(target.velocity_slope) * load
        + float(target.velocity_rir_coef or 0.0) * float(rir)
        + float(target.velocity_rep_coef or 0.0) * reps
    )
    if not np.isfinite(value) or value <= 0:
        return fallback
    half = 2.0 * float(target.velocity_residual_mad or 0.0)
    if half <= 0:
        half = max(0.02, value * 0.05)
    if method == "pooled":
        # The rep-count term makes any rep count printable; say when it is an extrapolation
        # rather than quietly presenting it as measured. No bound is imposed on purpose.
        extrapolated = False
        if target.reps_min is not None and target.reps_max is not None:
            extrapolated = not (int(target.reps_min) <= reps <= int(target.reps_max))
        if target.load_min is not None and target.load_max is not None:
            extrapolated = extrapolated or not (
                float(target.load_min) <= load <= float(target.load_max)
            )
        basis = "pooled_extrapolated" if extrapolated else "pooled"
        return (round(value, 4), round(value - half, 4), round(value + half, 4), basis)
    if target.load_min is None or target.load_max is None:
        return fallback
    if not (float(target.load_min) <= load <= float(target.load_max)):
        return fallback
    return (round(value, 4), round(value - half, 4), round(value + half, 4), "line")


def _pooled_covers(target, item) -> bool:
    """Whether the issued target already resolves every prescribed rep count.

    A pooled target carries an explicit rep term fitted over a range of rep counts, so it
    is evaluated at whatever rep count the set used rather than being frozen at one.
    """
    if str(target.fit_method or "").split("_")[0] != "pooled":
        return False
    if target.velocity_rep_coef is None:
        return False
    if target.reps_min is None or target.reps_max is None:
        return False
    return int(target.reps_min) <= int(item.reps_low) and int(item.reps_high) <= int(target.reps_max)


def _rep_targets(
    conn, result, item, primary, for_date: str, ids: list[str],
    *, policy: Mapping[str, Any] | None = None,
):
    """Freeze the calibration target for every other rep count the prescription allows.

    Targets are issued at the item's first prescribed rep count, so a 3-5 prescription used
    to carry only the rep-3 target and every 4- or 5-rep set was excluded as a rep mismatch
    even where the calibration had measured that rep count directly (DEC-VBT-11). Each rep
    count is resolved through the same ladder as the primary target, so nothing is
    extrapolated here: a rep count with no target of its own has no entry, and the
    comparison reports that rather than inventing a number. A pooled model already covers
    the range through its rep term and needs no vector.
    """
    low, high = int(item.reps_low), int(item.reps_high)
    if high <= low or _pooled_covers(primary, item):
        return ()
    entries = []
    for reps in range(low, high + 1):
        if reps == int(primary.rep_count):
            continue
        target = result.lookup(item.exercise_id, reps)
        if target is None:
            continue
        value, entry_low, entry_high, basis = _target_values(target, item)
        calibration_id = _persist_calibration(conn, target, for_date)
        ids.append(calibration_id)
        entries.append(VbtTarget(
            target_mps=float(value),
            low_mps=entry_low,
            high_mps=entry_high,
            rep_count=int(target.rep_count),
            rir_low=int(target.rir_band[0]),
            rir_high=int(target.rir_band[1]),
            scope=str(target.scope),
            family=target.vbt_family,
            n_sets=int(target.n_sets),
            n_sessions=int(target.n_sessions),
            method_version=str(target.method_version),
            calibration_id=calibration_id,
            source=str(target.source),
            fit_method=basis,
            velocity_slope=target.velocity_slope,
            velocity_intercept=target.velocity_intercept,
            velocity_rir_coef=target.velocity_rir_coef,
            velocity_residual_mad=target.velocity_residual_mad,
            velocity_rep_coef=target.velocity_rep_coef,
            reps_min=target.reps_min,
            reps_max=target.reps_max,
            load_min=target.load_min,
            load_max=target.load_max,
            velocity_r2=target.velocity_r2,
            fit_quality=target.fit_quality,
            median_rir_matched=target.median_rir_matched,
            median_mps=target.velocity_median,
            median_low_mps=target.velocity_low,
            median_high_mps=target.velocity_high,
            policy=dict(policy or {}),
        ).as_dict())
    return tuple(entries)


def _calibration_for(context: RuleContext, for_date: str, settings: VbtSettings):
    """Calibrate on the recent window with the profile's gates (DEC-VBT-15)."""
    return vbt_calibration.calibrate_recent(
        context.sets,
        for_date,
        window_days=settings.window_days,
        params=settings.calibration_params(),
    )


def _attach_vbt_targets(
    conn,
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    for_date: str,
    fallback_level: str,
    *,
    calibration: vbt_calibration.CalibrationResult | None = None,
    vbt_settings: VbtSettings | None = None,
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...], dict[str, Any]]:
    """Attach velocity targets from the per-lift calibration, when it is trustworthy.

    The calibration needs 12 sets across 3 sessions per lift before it produces a target; with
    the current export that is often unavailable, and the honest answer is "no target" rather
    than a plausible velocity.

    A session amended by a safety rule keeps its targets. A line or pooled target is evaluated
    at the prescribed load, RIR and reps, so a lighter set at the same effort is still
    comparable; the comparison uses the load actually used, and a set whose effort left the band
    or whose load/rep count left the fitted range is excluded rather than the whole workout. Only
    a plan item that no longer carries the lift, rep count or set group loses its target.

    A prescription with a rep range freezes one target per rep count in that range, so a 5-rep
    set is compared with the rep-5 target instead of being discarded against the rep-3 one
    (DEC-VBT-11). The frozen plan therefore records every target it can be judged against.
    """
    modified = bool(fallback_level != "full" or context.symptom_flare)
    if context.sets.empty:
        return items, (), {
            "status": "unavailable",
            "reason": "no stored sets",
            "session_modified": modified,
        }

    settings = vbt_settings or VbtSettings()
    policy = settings.policy()
    result = calibration or _calibration_for(context, for_date, settings)
    if not result.targets:
        return items, (), {
            "status": "unavailable",
            "reason": "no lift has 12 clean sets across 3 sessions with velocity",
            "session_modified": modified,
            "upgrade": "per-rep velocity and individual load-velocity profiles are deferred "
                       "(docs/technical/features/VBT-CALIBRATION.md)",
        }

    out: list[PrescriptionItem] = []
    ids: list[str] = []
    withheld: list[str] = []
    for item in items:
        if item.exercise_id in VBT_UNRELIABLE:
            # Chen et al. 2026 found hex-bar RIR-velocity relationships fail the accuracy bar;
            # a target here would be a confident-looking number the evidence does not support.
            withheld.append(item.exercise_id)
            out.append(item)
            continue
        target = result.lookup(item.exercise_id, item.reps_low)
        if target is None:
            out.append(item)
            continue
        value, low, high, basis = _target_values(target, item)
        calibration_id = _persist_calibration(conn, target, for_date)
        ids.append(calibration_id)
        per_rep = _rep_targets(
            conn, result, item, target, for_date, ids, policy=policy
        )
        out.append(
            replace(
                item,
                velocity_target=value,
                vbt_basis=(
                    f"{target.scope} · {target.n_sets} sets/{target.n_sessions} sessions · {basis}"
                ),
                vbt=VbtTarget(
                    target_mps=float(value),
                    low_mps=low,
                    high_mps=high,
                    rep_count=int(target.rep_count),
                    rir_low=int(target.rir_band[0]),
                    rir_high=int(target.rir_band[1]),
                    scope=str(target.scope),
                    family=target.vbt_family,
                    n_sets=int(target.n_sets),
                    n_sessions=int(target.n_sessions),
                    method_version=str(target.method_version),
                    calibration_id=calibration_id,
                    source=str(target.source),
                    fit_method=basis,
                    velocity_slope=target.velocity_slope,
                    velocity_intercept=target.velocity_intercept,
                    velocity_rir_coef=target.velocity_rir_coef,
                    velocity_residual_mad=target.velocity_residual_mad,
                    velocity_rep_coef=target.velocity_rep_coef,
                    reps_min=target.reps_min,
                    reps_max=target.reps_max,
                    load_min=target.load_min,
                    load_max=target.load_max,
                    velocity_r2=target.velocity_r2,
                    fit_quality=target.fit_quality,
                    median_rir_matched=target.median_rir_matched,
                    median_mps=target.velocity_median,
                    median_low_mps=target.velocity_low,
                    median_high_mps=target.velocity_high,
                    policy=dict(policy),
                    per_rep=per_rep,
                ),
            )
        )

    unique_ids = tuple(dict.fromkeys(ids))
    note = {
        "status": "available" if ids else "unavailable",
        "targets": len(ids),
        "session_modified": modified,
        "window_days": int(settings.window_days),
        "calibration_ids": list(unique_ids),
        "withheld": sorted(set(withheld)),
        "upgrade": "mean velocity only; per-rep velocity loss deferred (docs/technical/features/VBT-CALIBRATION.md)",
    }
    if not ids:
        note["reason"] = "no planned lift has a target at its prescribed rep count"
    return tuple(out), unique_ids, note


def _persist_calibration(conn, target, for_date: str) -> str:
    """Store the target (append-only) and return a stable id for the prescription to cite.

    The id covers every piece of target provenance, not only the numeric median and sample
    size: a lift target and a family target with coincidentally equal numbers are different
    objects. Existing rows are never updated; a changed target creates a new id.
    """
    params_hash = json.dumps(
        target.params, sort_keys=True, separators=(",", ":"), default=str
    )
    raw = (
        f"{target.exercise_id}|{target.scope}|{target.rep_count}|{target.rir_band}|"
        f"{target.velocity_median}|{target.velocity_low}|{target.velocity_high}|"
        f"{target.n_sets}|{target.n_sessions}|{target.velocity_mad}|"
        f"{target.method_version}|{target.vbt_family}|{target.source}|"
        f"{target.velocity_slope}|{target.velocity_intercept}|{target.velocity_rir_coef}|"
        f"{target.velocity_residual_mad}|{target.load_min}|{target.load_max}|"
        f"{target.fit_method}|{target.velocity_rep_coef}|{target.reps_min}|{target.reps_max}|"
        f"{target.window_start}|{params_hash}|{for_date}"
    )
    calibration_id = "vbt-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]
    existing = conn.execute(
        "SELECT 1 FROM vbt_calibration WHERE calibration_id = ?", (calibration_id,)
    ).fetchone()
    if existing is None:
        repositories.append_calibration(
            conn,
            calibration_id=calibration_id,
            exercise_id=target.exercise_id,
            vbt_family=target.vbt_family,
            scope=target.scope if target.scope in ("lift", "family") else "global_prior",
            rep_count=target.rep_count,
            rir_band=target.rir_band,
            velocity_median=target.velocity_median,
            velocity_mad=target.velocity_mad,
            velocity_low=target.velocity_low,
            velocity_high=target.velocity_high,
            n_sets=target.n_sets,
            n_sessions=target.n_sessions,
            method_version=target.method_version,
            params=target.params,
            window_start=target.window_start,
            window_end=for_date,
            source=str(target.source),
            velocity_slope=target.velocity_slope,
            velocity_intercept=target.velocity_intercept,
            velocity_rir_coef=target.velocity_rir_coef,
            velocity_residual_mad=target.velocity_residual_mad,
            load_min=target.load_min,
            load_max=target.load_max,
            fit_method=target.fit_method,
            velocity_rep_coef=target.velocity_rep_coef,
            reps_min=target.reps_min,
            reps_max=target.reps_max,
        )
    return calibration_id


def _apply_undulation(
    conn,
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    template: templates.SessionTemplate,
    thresholds: config_mod.Thresholds,
    for_date: str,
    decisions: Mapping[str, Any],
    undulation: undulation_mod.Undulation,
    *,
    maximal_hinge_allowed: bool = False,
    calibration_factors: Mapping[str, object] | None = None,
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...], Mapping[str, str] | None]:
    """Apply the week's rep schemes, rebuilding each item's load through the solver.

    A scheme is only applied where it is allowed: `maximal` is skipped for hinges, which fall
    back to the strength scheme. Loads are rebuilt before the fatigue and back-flare modifiers,
    so those still act on the final session.
    """
    week = int(context.block_week_index or 0)
    plan = undulation.for_week(week)
    if not plan:
        return items, (), None

    schemes = schemes_mod.Schemes.load()
    cycle_week = ((week - 1) % undulation.cycle_weeks) + 1
    # Power is quality work: a longer or shorter rep scheme would change its intent, so the
    # undulating accessory layer leaves it alone (DEC-POWER-01).
    power_ids = {
        exercise for slot in template.slots if slot.power for exercise in slot.exercises
    }
    out: list[PrescriptionItem] = []
    hinge_warnings: list[str] = []
    for item in items:
        if item.exercise_id in power_ids:
            out.append(item)
            continue
        layer = "main" if item.essential else "accessory"
        name = plan.get(layer)
        if not name:
            out.append(item)
            continue
        if not schemes.applicable(
            name, exercise_id=item.exercise_id, essential=item.essential,
            maximal_hinge_allowed=maximal_hinge_allowed,
        ):
            name = "strength" if item.essential else "accessory"
        scheme = schemes.get(name)
        pattern = context.entity(item.exercise_id).get("pattern")
        if (
            name == "maximal"
            and item.essential
            and str(pattern) == "hinge"
        ):
            hinge_warnings.append(
                f"DEC-RESOLVER-04: maximal hinge allowed for {item.exercise_id}; "
                "the ordinal spinal cap is load-blind, so treat the exposure with care"
            )
        if (item.reps_low, item.reps_high) == (scheme.reps_low, scheme.reps_high):
            out.append(item)
            continue
        slot = templates.Slot(
            id=f"dup:{item.exercise_id}",
            sets=item.sets,
            reps_low=scheme.reps_low,
            reps_high=scheme.reps_high,
            rir_low=item.rir_target,
            rir_high=item.rir_target,
            rest_s=item.rest_s,
            essential=item.essential,
            load_source="e1rm" if item.essential else "double_progression",
            exercise=item.exercise_id,
            flare=(
                "hold_effort" if item.flare == "hold"
                else "erector_dose" if item.flare == "dose"
                else None
            ),
        )
        rebuilt, _ = build_item(
            conn, context, slot, item.order_index, thresholds, for_date, decisions, template,
            calibration_factors=calibration_factors,
        )
        out.append(rebuilt)

    detail = ", ".join(f"{layer} {name}" for layer, name in plan.items())
    return tuple(out), (*hinge_warnings, f"DUP week {cycle_week}: {detail}"), dict(plan)


def _apply_back_flare_effort(
    items: tuple[PrescriptionItem, ...],
    context: RuleContext,
    thresholds: config_mod.Thresholds,
    *,
    target_rir: int | None = None,
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...]]:
    """Apply the back-flare main-lift effort hold after the per-lift adjustment.

    The hold changes the displayed RIR, so the load must be solved at the final RIR. Applying
    it inside build_item made a low-adjustment item solve at RIR 3 and then display RIR 4,
    which left the load slightly high (DEC-BACK-03). A final RIR already at the hold level is
    reviewed unchanged rather than re-solved.
    """
    out: list[PrescriptionItem] = []
    changed: list[str] = []
    hold_rir = int(target_rir if target_rir is not None else thresholds.back_flare_main_rir)
    for item in items:
        if item.flare != "hold" or item.effort_model == "quality" or item.rir_target is None:
            out.append(item)
            continue
        target = max(int(item.rir_target), hold_rir)
        if target == item.rir_target:
            out.append(replace(item, flare="reviewed"))
            continue
        new_load = item.load_kg
        if (new_load is not None and new_load > 0
                and item.load_basis != "bodyweight_total"):
            base_e1rm = e1rm_mod.epley_rir_adjusted(
                float(new_load), int(item.reps_low), int(item.rir_target)
            )
            new_load = loads.solve_load(
                base_e1rm, int(item.reps_low), target, item.rounding_increment_kg
            )
        refs = item.rationale_refs
        if "MOD-BACK-001" not in refs:
            refs += ("MOD-BACK-001",)
        if context.symptom_on and f"symptom:{context.symptom_on}" not in refs:
            refs += (f"symptom:{context.symptom_on}",)
        changed.append(item.exercise_id)
        out.append(replace(
            item, rir_target=target, load_kg=new_load, rationale_refs=refs,
        ))
    return tuple(out), tuple(changed)


def _apply_back_flare_dose(
    items: tuple[PrescriptionItem, ...],
    context: RuleContext,
    thresholds: config_mod.Thresholds,
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...]]:
    """Apply the weeks 1-3 erector dose as a ceiling after the per-lift adjustment has run.

    Readiness may already have removed a set; the ceiling preserves that lower dose instead of
    restoring the third set (DEC-SPINE-07). A no-op item is marked `reviewed`, not cited.
    """
    out: list[PrescriptionItem] = []
    changed: list[str] = []
    for item in items:
        if item.flare != "dose":
            out.append(item)
            continue
        sets = min(int(item.sets), int(thresholds.back_flare_erector_sets))
        added = float(thresholds.back_flare_erector_added_kg)
        basis = "bodyweight_total" if added == 0 else "external"
        differs = (
            sets != item.sets
            or item.load_kg != added
            or item.load_basis != basis
        )
        refs = item.rationale_refs
        if differs:
            refs = refs + ("MOD-BACK-001",)
            if context.symptom_on:
                refs = refs + (f"symptom:{context.symptom_on}",)
            changed.append(item.exercise_id)
        out.append(
            replace(
                item,
                sets=sets,
                load_kg=added,
                load_basis=basis,
                rationale_refs=refs,
                unknown_load_reason=None,
                flare="dose" if differs else "reviewed",
            )
        )
    return tuple(out), tuple(changed)

def _apply_compensation(
    conn,
    context,
    items,
    *,
    for_date: str,
    session_type: str,
    template,
    thresholds,
    decisions,
    budget_note,
    config,
    calibration_factors,
    projected_items=(),
    projected_sessions=0,
):
    """Apply the selected 9b compensation slot. Only a real, executable load is added."""
    if not budget_note.get("enabled") or not config.compensation_apply:
        return tuple(items), (), {
            "status": "disabled",
            "reason": "budget or compensation apply is off",
        }

    rows = [
        {
            "exercise_id": item.exercise_id,
            "sets": int(item.sets),
            "essential": bool(item.essential),
            "rest_s": int(item.rest_s or 0),
            "key": volume_budget_mod.pattern_key(item.exercise_id),
        }
        for item in items
    ]
    data = volume_budget_mod.report(
        conn, for_date, config=config, session_type=session_type,
        projected_items=projected_items, projected_sessions=projected_sessions,
    )
    projected = volume_budget_mod.projection(
        data["completed"],
        volume_budget_mod.pattern_sets(rows),
        [entry["sets"] for entry in data["future"]],
    )
    selection = volume_budget_mod.simulate_compensation(
        session_type=session_type,
        rows=rows,
        completed=data["completed"],
        effective=data["effective_targets"],
        projected=projected,
        config=config,
    )
    if selection.get("status") != "simulated" or not selection.get("selected"):
        return tuple(items), (), {
            "status": selection.get("status"),
            "selection": selection,
        }

    selected = dict(selection["selected"])
    exercise_id = str(selected["exercise_id"])
    if any(item.exercise_id == exercise_id for item in items):
        return tuple(items), (), {
            "status": "already_present",
            "selection": selection,
        }
    slot = templates.Slot(
        id=f"compensation:{exercise_id}",
        sets=int(selected["sets"]),
        reps_low=int(selected["reps_low"]),
        reps_high=int(selected["reps_high"]),
        rir_low=int(selected["rir_low"]),
        rir_high=int(selected["rir_high"]),
        rest_s=int(selected["rest_s"]),
        essential=False,
        load_source=str(selected["load_source"]),
        exercise=exercise_id,
    )
    item, slot_warnings = build_item(
        conn, context, slot, len(items), thresholds, for_date, decisions, template,
        calibration_factors=calibration_factors, exercise_id=exercise_id,
    )
    if item.load_kg is None or item.unknown_load_reason is not None:
        # Retry with the e1RM basis so a manual e1RM can satisfy 9b.
        if str(slot.load_source) != "e1rm":
            retry_slot = replace(slot, load_source="e1rm")
            retry, retry_warnings = build_item(
                conn, context, retry_slot, len(items), thresholds, for_date, decisions,
                template, calibration_factors=calibration_factors,
                exercise_id=exercise_id,
            )
            if retry.load_kg is not None and retry.unknown_load_reason is None:
                item = retry
                slot_warnings = tuple(slot_warnings) + tuple(retry_warnings)
        if item.load_kg is None or item.unknown_load_reason is not None:
            reason = item.unknown_load_reason or "no executable load"
            return tuple(items), (
                f"MOD-VOL-004: compensation {exercise_id} refused: {reason}; "
                "record an e1RM and rebuild",
            ), {
                "status": "refused",
                "selection": selection,
                "reason": reason,
            }
    item = replace(
        item, rationale_refs=item.rationale_refs + ("MOD-VOL-004",),
    )
    warning = (
        f"MOD-VOL-004: compensation {exercise_id} ({selected['group']}) "
        f"{selected['sets']} sets from {selection.get('source')}"
    )
    return tuple(items) + (item,), (warning,) + tuple(slot_warnings), {
        "status": "applied",
        "selection": selection,
        "selected": selected,
    }


def _resolve_flare_policy(slot, entity, power_exercise: bool, context) -> str:
    """Resolve the back-flare treatment for one item (DEC-SPINE-07).

    Only a live flare applies anything. Power work is untouched. Direct-erector work gets the
    dose branch; an explicit slot override wins next; otherwise an essential item or any
    high-fatigue spinal lift is held. A 'reviewed' item is eligible but already at the RIR
    floor, so it is recorded in the modifier note rather than cited.
    """
    if context.symptom_flare is not True or power_exercise:
        return "none"
    if slot.flare == "erector_dose" or entity.get("direct_erector", False):
        return "dose"
    if slot.flare == "hold_effort":
        return "hold"
    if slot.essential or entity.get("high_fatigue_spinal", False):
        return "hold"
    return "none"


def build_item(
    conn,
    context: RuleContext,
    slot: templates.Slot,
    index: int,
    thresholds: config_mod.Thresholds,
    for_date: str,
    decisions: Mapping[str, Any],
    template: templates.SessionTemplate,
    *,
    calibration_factors: Mapping[str, object] | None = None,
    exercise_id: str | None = None,
) -> tuple[PrescriptionItem, tuple[str, ...]]:
    """Build one item from a slot, solving its load from stored history.

    Kept separate from the loop so callers can rebuild a single item without re-deriving loads
    themselves; every caller must use the same solver as the deterministic path, or the two
    would drift.
    """
    warnings: list[str] = []
    if exercise_id is None:
        exercise_id, chosen_variant = _choose_exercise(slot, context)
        if chosen_variant:
            warnings.append(f"{slot.id}: chose {exercise_id} from {list(slot.variants)}")
    else:
        # Selection already validated the candidate against constraints/suitability.
        chosen_variant = False

    increment = thresholds.increment_for(exercise_id)
    props = context.entity(exercise_id)
    bodyweight = bool(props.get("bodyweight_type", False))
    # A power jump is never load-progressed, even when an item is rebuilt through a
    # generic slot. The pattern check is the backstop; the template also uses bodyweight.
    power_exercise = bool(slot.power) or str(props.get("pattern")) == "power_jump"
    effort_model = "quality" if power_exercise else "rir"
    quality_stop = (
        str(slot.quality_stop or QUALITY_STOP_DEFAULT) if power_exercise else None
    )
    flare = _resolve_flare_policy(slot, props, power_exercise, context)
    # Back-flare effort is applied after the per-lift adjustment so its RIR bump cannot make the
    # pre-adjustment load basis harder than the shown final set (DEC-BACK-03).
    effective_rir = None if power_exercise else slot.rir_low
    load: float | None
    refs: tuple[str, ...] = ()
    unknown_reason: str | None = None
    e1rm_source_sets: int | None = None
    e1rm_for_intensity: float | None = None
    e1rm_ref: str | None = None
    e1rm_quality: str | None = None
    e1rm_age_days: int | None = None
    decayed = False
    decay_factor = 1.0

    if calibration_factors is None:
        calibration_factors = e1rm_calibration_feature.factors(
            conn, for_date, window_days=thresholds.e1rm_window_days
        )
    if power_exercise:
        if bodyweight:
            load = 0.0
        else:
            load = None
            unknown_reason = f"{exercise_id}: power work is bodyweight/implement-only"
    elif slot.load_source == "bodyweight":
        if bodyweight:
            load = 0.0
            if not slot.power:
                warnings.append(
                    f"{exercise_id}: bodyweight; progress by reps or sets, not load"
                )
        else:
            load = None
            unknown_reason = (
                f"{exercise_id}: bodyweight load_source on a non-bodyweight exercise"
            )
    elif slot.load_source == "e1rm":
        found = _latest_load_base(conn, context, exercise_id, for_date,
                                  thresholds.e1rm_window_days, calibration_factors,
                                  source=thresholds.e1rm_source,
                                  robust_window_days=thresholds.e1rm_robust_window_days)
        if found is None:
            # No recent e1RM is common after a layoff. Reusing the last working load is
            # safer than refusing to prescribe: the load is a real, previously managed
            # weight, and the warning makes the staleness visible.
            last_set = _last_working_set(context, exercise_id)
            if last_set is None:
                load = None
                refs = ()
                unknown_reason = (
                    f"no usable e1RM for {exercise_id} in the last "
                    f"{thresholds.e1rm_window_days} days, and no earlier working load"
                )
            else:
                prior_load, ref = last_set
                load = loads.round_down(prior_load, increment)
                refs = ("PRG-RIR-001", ref)
                warnings.append(
                    f"{exercise_id}: no e1RM in the last "
                    f"{thresholds.e1rm_window_days} days; reused the last working load"
                )
        else:
            e1rm_kg = found.kg
            ref = found.ref
            calibrated = found.calibrated
            decayed = found.decayed
            coverage = found.coverage
            decay_factor = found.decay
            e1rm_for_intensity = e1rm_kg
            e1rm_source_sets = coverage
            e1rm_ref = ref
            e1rm_quality = found.quality
            e1rm_age_days = found.age_days
            if coverage == 1:
                warnings.append(
                    f"{exercise_id}: e1RM source has one eligible set; confidence limited"
                )
            elif coverage is not None and thresholds.e1rm_source == config_mod.E1RM_MEDIAN:
                # Say what the estimate summarised: a median is not a single stored set, and
                # the cited reference names only the most recent contributor.
                warnings.append(
                    f"{exercise_id}: e1RM is the median of {coverage} sets over up to "
                    f"{thresholds.e1rm_robust_window_days} days"
                )
            load = loads.solve_load(e1rm_kg, slot.reps_low, effective_rir, increment)
            refs = ("PRG-RIR-001", ref)
            if calibrated:
                refs += ("MOD-E1RM-001",)
                warnings.append(
                    f"{exercise_id}: e1RM calibrated from measured tests "
                    f"(x{float(calibration_factors[exercise_id].correction_factor):.3f})"
                )
            if decayed:
                refs += ("MOD-E1RM-DECAY-001",)
                warnings.append(
                    f"{exercise_id}: e1RM is old; decayed for the load basis "
                    f"({e1rm_kg:g} kg effective)"
                )
            if ref.startswith("e1rm_override:"):
                warnings.append(
                    f"{exercise_id}: using a manual e1RM override ({e1rm_kg:g} kg)"
                )
            calibration_row = (calibration_factors or {}).get(exercise_id)
            advisory = _e1rm_plausibility(
                context, exercise_id, e1rm_kg, for_date, thresholds,
                calibration_factor=(
                    1.0 if calibration_row is None
                    else float(calibration_row.correction_factor)
                ),
            )
            if advisory:
                warnings.append(advisory)
    else:
        found = _last_working_set(context, exercise_id)
        if found is None and bodyweight:
            # Bodyweight work needs no history to start: week 1 of an erector ramp is
            # bodyweight by definition, so prescribing 0 is correct, not a guess.
            load = 0.0
            refs = ()
            warnings.append(f"{exercise_id}: no history; starting at bodyweight")
        elif found is None:
            load = None
            refs = ()
            unknown_reason = f"no working history for {exercise_id}"
        else:
            prior_load, ref = found
            decision = decisions.get(exercise_id, {}).get("decision", "hold_load")
            if bodyweight and prior_load == 0:
                # Unweighted bodyweight work: adding 0.5 kg to nothing is not a
                # progression. Bodyweight progression acts on reps or sets instead
                # (DEC-LOAD-02), so the load stays 0 and the warning says why.
                load = 0.0
                warnings.append(
                    f"{exercise_id}: bodyweight, progress by reps or sets, not load"
                )
            else:
                load = prior_load + increment if decision == "add_increment" else prior_load
                load = loads.round_down(load, increment)
            refs = ("PRG-DP-001", ref)

    if power_exercise:
        # A power set is not progressed by load or scored by RIR; the rationale is intent and
        # quality, so no rule citation is attached and the warning carries the stop rule.
        refs = ()
        warnings.append(f"{exercise_id}: power work — {quality_stop}")

    if flare == "hold":
        refs = refs + ("MOD-BACK-001",)
        if context.symptom_on:
            refs = refs + (f"symptom:{context.symptom_on}",)

    item = PrescriptionItem(
        order_index=index,
        exercise_id=exercise_id,
        sets=slot.sets,
        reps_low=slot.reps_low,
        reps_high=slot.reps_high,
        load_kg=load,
        load_basis=(
            "bodyweight_total"
            if bodyweight and (load in (None, 0.0))
            else "external"
        ),
        rounding_increment_kg=increment,
        rir_target=effective_rir,
        rest_s=slot.rest_s,
        essential=slot.essential,
        reps_unit="seconds" if context.entity(exercise_id).get("time_based") else "reps",
        flare=flare,
        effort_model=effort_model,
        quality_stop=quality_stop,
        rationale_refs=refs,
        time_cap_s=template.time_cap_s if slot.essential else None,
        unknown_load_reason=unknown_reason,
        e1rm_source_sets=e1rm_source_sets,
        e1rm_kg=e1rm_for_intensity,
        e1rm_ref=e1rm_ref,
        e1rm_quality=e1rm_quality,
        e1rm_age_days=e1rm_age_days,
        intensity=(
            float(load) / float(e1rm_for_intensity)
            if load not in (None, 0) and e1rm_for_intensity not in (None, 0)
            else None
        ),
        load_factor=decay_factor if decayed else 1.0,
    )
    return item, tuple(warnings)


def resolve_replacement(
    conn,
    *,
    for_date: str,
    session_type: str,
    exercise_id: str,
    sets: int,
    reps_low: int,
    reps_high: int,
    rir_target: int | None,
    rest_s: int | None,
    essential: bool,
    order_index: int,
) -> tuple[PrescriptionItem, tuple[str, ...], dict[str, Any]]:
    """Re-solve one swapped exercise through the normal prescription solver.

    The replacement keeps the slot's sets/reps/RIR shape but gets its own load, warm-up ramps
    and VBT target from its own history and calibration. It is deliberately not the old lift's
    load: the only thing carried across is the plan identity and the substitution provenance.
    """
    resolved = settings_profile.feature_settings(conn, for_date)
    template = templates.SessionTemplate.load(session_type)
    context = RuleContext.from_store(
        conn, end=for_date, rep_ranges=template.rep_ranges()
    )
    props = context.entity(exercise_id)
    slot = templates.Slot(
        id=f"swap-{order_index}",
        sets=int(sets),
        reps_low=int(reps_low),
        reps_high=int(reps_high),
        rir_low=rir_target,
        rir_high=rir_target,
        rest_s=rest_s,
        essential=bool(essential),
        load_source=(
            "bodyweight" if props.get("bodyweight_type")
            else "e1rm" if essential
            else "double_progression"
        ),
        exercise=exercise_id,
    )
    item, warnings = build_item(
        conn,
        context,
        slot,
        int(order_index),
        resolved.thresholds,
        for_date,
        {},
        template,
        exercise_id=exercise_id,
    )
    # A replacement is performed mid-session, so the live back-flare treatment must reach it too.
    # The effort hold re-solves the load at the final RIR and the dose ceiling can change the
    # sets, so both run before the ramps are attached (DEC-BACK-03); with no flare both are no-ops.
    items, _ = _apply_back_flare_effort((item,), context, resolved.thresholds)
    items, _ = _apply_back_flare_dose(items, context, resolved.thresholds)
    item = warmup.attach(items, config=resolved.warmup)[0]
    items, _, vbt_note = _attach_vbt_targets(
        conn, context, (item,), for_date, "full",
        calibration=_calibration_for(context, for_date, resolved.vbt),
        vbt_settings=resolved.vbt,
    )
    return items[0], warnings, vbt_note


def _choose_exercise(slot: templates.Slot, context: RuleContext) -> tuple[str, bool]:
    """Pick one exercise for a slot; variants resolve to whichever was trained most recently."""
    if len(slot.exercises) == 1:
        return slot.exercises[0], False

    latest: tuple[pd.Timestamp, str] | None = None
    for exercise_id in slot.exercises:
        history = context.sets[context.sets["exercise_id"] == exercise_id]
        if history.empty:
            continue
        when = history["date"].max()
        if latest is None or when > latest[0]:
            latest = (when, exercise_id)
    if latest is None:
        # Nothing trained yet: take the first variant in config order so the choice is
        # reproducible rather than dependent on dict ordering.
        return slot.exercises[0], True
    return latest[1], True


def _e1rm_decay(context: RuleContext, age_days: float) -> float:
    """Age decay, unless the continuity modifier already handles a long gap.

    A gap of 28+ days triggers MOD-GAP-001's load reduction; decaying the e1RM as well would
    double-count the same absence. A stale lift while training continues (small gap) still
    decays normally.
    """
    if context.gap_days is not None and context.gap_days >= 28:
        return 1.0
    return e1rm_decay_feature.factor(age_days)


def _latest_load_base(
    conn, context: RuleContext, exercise_id: str, for_date: str, window_days: int,
    calibration_factors: Mapping[str, object] | None = None,
    *,
    source: str = config_mod.E1RM_BEST_USABLE,
    robust_window_days: int = 28,
) -> e1rm_source_feature.LoadBaseEstimate | None:
    """Adapter around the pure load-base selector.

    The selector owns the algorithm; this function owns the store lookup and the engine's
    continuity-aware decay. Calibration factors are already in force when they arrive.
    """
    override = queries.e1rm_override(conn, exercise_id, for_date)
    calibration = (calibration_factors or {}).get(exercise_id)
    calibration_factor = 1.0 if calibration is None else float(calibration.correction_factor)
    return e1rm_source_feature.select_load_base(
        context.sets,
        exercise_id=exercise_id,
        for_date=for_date,
        window_days=window_days,
        robust_window_days=robust_window_days,
        source=source,
        override=override,
        calibration_factor=calibration_factor,
        decay_factor=lambda age: _e1rm_decay(context, age),
        history_equivalents=exercises_mod.history_equivalents(exercise_id),
    )


def _latest_e1rm(
    conn, context: RuleContext, exercise_id: str, for_date: str, window_days: int,
    calibration_factors: Mapping[str, object] | None = None,
    *,
    source: str = config_mod.E1RM_BEST_USABLE,
    robust_window_days: int = 28,
) -> tuple[float, str, bool, bool, int | None, float] | None:
    """Compatibility wrapper returning the engine's original tuple shape."""
    estimate = _latest_load_base(
        conn,
        context,
        exercise_id,
        for_date,
        window_days,
        calibration_factors,
        source=source,
        robust_window_days=robust_window_days,
    )
    if estimate is None:
        return None
    return (
        estimate.kg,
        estimate.ref,
        estimate.calibrated,
        estimate.decayed,
        estimate.coverage,
        estimate.decay,
    )


def _e1rm_plausibility(
    context: RuleContext,
    exercise_id: str,
    used_e1rm: float | None,
    for_date: str,
    thresholds,
    *,
    calibration_factor: float = 1.0,
) -> str | None:
    """An advisory when the load base sits far above this lift's recent typical estimate.

    Advisory, never policy: it changes no load, no set and no verdict — the precedent is the
    injury and recent-stress signals (DEC-INJURY-01, DEC-STRESS-01). It catches a *single-point*
    error in the load base: a measured override set far above history, a best-of-window estimate
    after a config flip, or a median that had to fall back to the older window. It is
    deliberately blind to a systematic bias in the whole e1RM distribution, because that cannot
    be seen in the distribution itself: MOD-E1RM-001 measures it against real tests.

    The reference is the median *working-set* e1RM over the recent window, decayed to the
    prescription date like the value it judges, so the comparison is like for like. Under the
    default `median` selector with ordinary history the two numbers are the same and this
    function is silent by construction (DEC-E1RM-PLAUS-01).
    """
    if not thresholds.plausibility_enabled or used_e1rm is None:
        return None
    frame = context.sets
    if frame.empty or "e1rm_kg" not in frame:
        return None
    cutoff = pd.Timestamp(for_date) - pd.Timedelta(
        days=thresholds.plausibility_reference_days
    )
    reference = frame[
        frame["exercise_id"].isin(exercises_mod.history_equivalents(exercise_id))
        & frame["e1rm_kg"].notna()
        & (frame["date"] >= cutoff)
    ]
    if "is_working_set" in reference.columns:
        reference = reference[reference["is_working_set"].astype(bool)]
    if len(reference) < thresholds.plausibility_min_sets:
        # Too little recent work to call anything implausible: say nothing rather than guess.
        return None
    ages = (pd.Timestamp(for_date) - reference["date"]).dt.days
    effective = [
        float(value) * _e1rm_decay(context, int(age))
        for value, age in zip(reference["e1rm_kg"], ages, strict=True)
    ]
    typical = float(pd.Series(effective).median())
    if typical <= 0:
        return None
    excess = float(used_e1rm) / typical - 1.0
    # A measured-test calibration is evidence, not an error, so the band widens by whatever it
    # justified: the advisory must not tell the athlete to distrust the one correction that is
    # checked against reality (MOD-E1RM-001). Its own warning already explains that load.
    allowed = thresholds.plausibility_max_above_reference + max(
        0.0, float(calibration_factor) - 1.0
    )
    if excess <= allowed:
        return None
    return (
        f"{exercise_id}: the e1RM behind this load ({float(used_e1rm):g} kg) is "
        f"{excess:.0%} above the recent median for this lift ({typical:g} kg from "
        f"{len(reference)} working sets in {thresholds.plausibility_reference_days} days); "
        "check the source before lifting — the load is unchanged (DEC-E1RM-PLAUS-01)"
    )


def _last_working_set(
    context: RuleContext, exercise_id: str
) -> tuple[float, str] | None:
    """The most recent working load, for double progression."""
    if context.sets.empty:
        return None
    usable = context.sets[
        context.sets["exercise_id"].isin(exercises_mod.history_equivalents(exercise_id))
        & context.sets["is_working_set"]
        & context.sets["load_kg"].notna()
    ]
    if usable.empty:
        return None
    row = usable.sort_values(["date", "set_id"]).iloc[-1]
    return float(row["load_kg"]), f"set:{row['session_id']}/{int(row['set_id'])}"


def validate_prescription(
    items: tuple[PrescriptionItem, ...],
    context: RuleContext,
    document,
    session_type: str,
    for_date: str,
) -> list[str]:
    """V0-SCOPE §4.4: a prescription must be executable before it is shown."""
    issues: list[str] = []

    for item in items:
        if item.load_kg is None:
            issues.append(f"NO_LOAD:{item.exercise_id}:{item.unknown_load_reason}")
            continue
        if item.load_basis == "bodyweight_total" and item.load_kg == 0:
            continue  # unweighted bodyweight: 0 is the correct load, not a missing one
        if item.load_kg <= 0:
            issues.append(f"LOAD_NOT_POSITIVE:{item.exercise_id}:{item.load_kg}")
        if not loads.is_multiple_of(item.load_kg, item.rounding_increment_kg):
            issues.append(
                f"LOAD_NOT_EXECUTABLE:{item.exercise_id}:{item.load_kg} "
                f"is not a multiple of {item.rounding_increment_kg}"
            )
        if (
            context.entity(item.exercise_id).get("direct_erector", False)
            and session_type in {"hinge", "bench_hinge"}
        ):
            # PRG-SCHED-001: direct erector work never belongs on the hinge day.
            issues.append(f"ERECTOR_ON_HINGE_DAY:{item.exercise_id}")

        if (
            context.entity(item.exercise_id).get("primary_compound", False)
            and item.effort_model == "rir"
            and item.rir_target is not None
        ):
            # PRG-RIR-001: the effort window is a rule, not a suggestion. This check matters
            # whenever a target RIR is not guaranteed by the template.
            params = document.rule("PRG-RIR-001").params
            window = (params.get("per_exercise_rir") or {}).get(
                item.exercise_id, params.get("default_rir")
            )
            if window:
                low, high = int(window["min"]), int(window["max"])
                if not low <= item.rir_target <= high:
                    issues.append(
                        f"RIR_OUTSIDE_WINDOW:{item.exercise_id}:{item.rir_target} "
                        f"not in {low}-{high}"
                    )

    rule = document.rule("PRG-SPINE-001")
    week, cost, cap, mix = _week_spinal(rule, context, items, for_date)
    if cost > cap:
        # Name the exposures: "move one of these" is actionable, "over the cap" is not.
        composition = ", ".join(f"{ex} x{n}" for ex, n in sorted(mix.items()))
        issues.append(
            f"SPINAL_CAP:{week}:cost {cost:g} exceeds cap {cap:g}"
            + (f" ({composition})" if composition else "")
        )

    return issues


def validate_references(
    prescription: Prescription,
    context: RuleContext,
    conn,
    document=None,
) -> list[str]:
    """Every rationale reference must resolve (V0-SCOPE §4.8).

    Rule ids must exist in the document; data references must name a stored set, or a
    readiness row when the fatigue modifier fired. A citation that resolves to nothing is a
    hallucination even when Python produced it.
    """
    document = document or load_document()
    known = set(document.rule_ids) | {
        str(modifier.get("id")) for modifier in document.modifiers
    }
    problems: list[str] = []
    for item in prescription.items:
        for ref in item.rationale_refs:
            if RULE_REF_RE.match(ref):
                if ref not in known:
                    problems.append(f"{item.exercise_id}: unknown rule {ref}")
            elif ref.startswith("e1rm_override:"):
                try:
                    override_id = int(ref.split(":", 1)[1])
                except ValueError:
                    problems.append(f"{item.exercise_id}: malformed reference {ref}")
                else:
                    if queries.e1rm_override_by_id(conn, override_id) is None:
                        problems.append(f"{item.exercise_id}: no e1RM override for {ref}")
            elif not policy_mod.resolve_reference(context, ref):
                problems.append(f"{item.exercise_id}: unresolvable reference {ref}")
    return problems


def _apply_exposure_trim(
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    for_date: str,
    *,
    conn,
    enabled: bool,
    skip: Collection[str] = (),
    report: exposure_ratio_feature.ExposureReport | None = None,
    config: exposure_ratio_feature.ExposureConfig | None = None,
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...], dict]:
    """Trim accessory sets when the rolling hard-set exposure is high (MOD-EXP-001).

    Opt-in and off by default (DEC-EXPOSURE-02). The ratio is contested; this only ever
    removes non-essential accessory sets, never a main lift or essential item, and never a set
    an earlier modifier reduced or under-MEV just added today.
    """
    if not enabled:
        return items, (), {"enabled": False, "applied": False}
    cfg = config or exposure_ratio_feature.ExposureConfig.load()
    found = report or exposure_ratio_feature.compute(conn, for_date, cfg)
    if found.signal != "high":
        return items, (), {
            "enabled": True, "applied": False, "signal": found.signal,
            "ratio": found.ratio, "abstain": list(found.abstain),
        }

    def group_of(exercise_id: str) -> str:
        return volume_feature.volume_target_key(
            str(context.entity(exercise_id).get("pattern") or "")
        )

    out = list(items)
    trimmed: list[str] = []
    budget = cfg.trim_max_sets_per_session
    for group in found.groups:
        if group.signal != "high" or budget <= 0:
            continue
        for index, item in enumerate(out):
            if budget <= 0:
                break
            if item.essential or not item.exercise_id:
                continue
            if item.exercise_id in skip or item.exercise_id in trimmed:
                continue
            if group_of(item.exercise_id) != group.group:
                continue
            if item.sets <= cfg.trim_floor_sets:
                continue
            take = min(cfg.trim_max_sets_per_item, item.sets - cfg.trim_floor_sets, budget)
            if take <= 0:
                continue
            out[index] = replace(
                item,
                sets=item.sets - take,
                rationale_refs=item.rationale_refs + ("MOD-EXP-001",),
            )
            trimmed.append(item.exercise_id)
            budget -= take
            break

    if not trimmed:
        return tuple(out), (), {
            "enabled": True, "applied": False, "signal": "high",
            "ratio": found.ratio, "reason": "no eligible accessory set",
            "groups": [group.as_dict() for group in found.groups],
        }
    warning = (
        f"MOD-EXP-001: exposure ratio {found.ratio:.2f} is high; trimmed "
        + ", ".join(f"{exercise_id} -1" for exercise_id in trimmed)
    )
    return tuple(out), (warning,), {
        "enabled": True, "applied": True, "signal": "high",
        "ratio": found.ratio, "trimmed": trimmed,
        "groups": [group.as_dict() for group in found.groups],
    }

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
import threading
from collections import OrderedDict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from typing import Any, cast

import numpy as np
import pandas as pd

from strength_coach import __version__, settings_profile
from strength_coach.domain import e1rm as e1rm_mod
from strength_coach.features import continuity_calibration, recovery_guard, vbt_calibration
from strength_coach.features import e1rm_decay as e1rm_decay_feature
from strength_coach.features import e1rm_source as e1rm_source_feature
from strength_coach.features import exposure as exposure_ratio_feature
from strength_coach.features import injury_signal as injury_signal_mod
from strength_coach.features import lift_adjustment as lift_adjustment_feature
from strength_coach.features import recent_stress as recent_stress_feature
from strength_coach.features import volume as volume_feature
from strength_coach.features.vbt_settings import VbtSettings
from strength_coach.prescribe import config as config_mod
from strength_coach.prescribe import constraints as constraints_mod
from strength_coach.prescribe import deload as deload_mod
from strength_coach.prescribe import gather, load_guard, loads, resolver_policy, templates, warmup
from strength_coach.prescribe import minimum_session as minimum_session_mod
from strength_coach.prescribe import schemes as schemes_mod
from strength_coach.prescribe import selection as selection_mod
from strength_coach.prescribe import technique_throttle as technique_throttle_mod
from strength_coach.prescribe import time_fit as time_fit_mod
from strength_coach.prescribe import top_set as top_set_mod
from strength_coach.prescribe import undulation as undulation_mod
from strength_coach.prescribe import volume_budget as volume_budget_mod
from strength_coach.prescribe.gather import load_config_bundle
from strength_coach.prescribe.inputs import (
    SCHEMA_VERSION,
    ConfigBundle,
    DerivedInputs,
    HistoryInputs,
    PrescriptionInputs,
    override_in_force,
    unfreeze,
)
from strength_coach.prescribe.models import Prescription, PrescriptionItem, VbtTarget
from strength_coach.prescribe.store_view import DocumentView, StoreView
from strength_coach.rules import History, RuleContext, evaluate, registry
from strength_coach.rules import policy as policy_mod
from strength_coach.rules.loader import load_document_text
from strength_coach.store import queries, repositories
from strength_coach.utils import exercises as exercises_mod
from strength_coach.utils import pattern_registry

RULE_REF_RE = re.compile(r"^(PRG|MOD)(?:-[A-Z0-9]+)+-\d{3}$")
# The only remaining load cap is the injury ceiling and the per-lift adjustment.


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
    store: StoreView | DocumentView,
    derived: DerivedInputs,
    *,
    for_date: str,
    requested_session_type: str,
    options,
    resolver_mod,
    session_types_body: str | None = None,
) -> Prescription:
    """Build the safe accessory-only session used when no main lift is eligible."""
    fallback_options = replace(
        options,
        minimum_session=True,
        minimum_accessories_only=True,
        minimum_target_minutes=30,
    )
    resolved = resolver_mod.build_resolved(
        store.conn,
        for_date=for_date,
        session_type=minimum_session_mod.ACCESSORY_SESSION_TYPE,
        inputs=fallback_options,
        store=store,
    )
    signal = derived.injury_signal
    active = list(signal.active_regions)
    base = (
        templates.SessionTemplate.from_document(requested_session_type, session_types_body)
        if session_types_body is not None
        else templates.SessionTemplate.load(requested_session_type)
    )
    main_slot = next(
        (slot for slot in base.slots if base.primary_exercise in slot.exercises),
        None,
    )
    # The view's taxonomy is the one the build was given: a document build derives it from
    # `catalogue.taxonomy`, so reading the process singleton here would make the fallback's
    # omitted-pattern note depend on files the replay never read. The adapter view always
    # carries a taxonomy; the fallback keeps the guard for a view built without one.
    entities = (
        store.taxonomy.entities
        if store.taxonomy is not None
        else exercises_mod.taxonomy().entities
    )
    primary_exercise = base.primary_exercise
    pattern = (
        (entities.get(primary_exercise) or {}).get("pattern")
        if primary_exercise is not None else None
    )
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


def _drop_branch_applies(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    session_type: str,
    drop_confirmed: bool,
    projected_items: tuple[Mapping[str, Any], ...],
    projected_sessions: int,
    features,
    budget,
) -> bool:
    """Whether the volume-drop branch replaces this session.

    It is decided before resolver dispatch: a derived session (technique or volume_fill_*) is
    built by the fixed path, because the resolver only assigns exercises to a normal template and
    rejects a replaced session as infeasible.

    The resolved settings and budget are injected so this decision shares the build's one
    configuration read instead of loading its own.
    """
    if session_type not in templates.SESSION_TYPES:
        return False
    budget = replace(
        budget,
        set_accounting=features.volume.set_accounting,
        indirect_by_group=features.volume.indirect_by_group or {},
    )
    plan = volume_budget_mod.plan_drop_from_store(
        store,
        for_date,
        session_type,
        config=budget,
        confirmed=drop_confirmed,
        projected_items=projected_items,
        projected_sessions=projected_sessions,
    )
    return bool(plan.get("applied"))


def _resolve_build_mode(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    session_type: str,
    template: templates.SessionTemplate | None,
    use_resolver: bool | None,
    minimum_session: bool,
    minimum_accessories_only: bool,
    minimum_target_minutes: int | None,
    required_minutes: int,
    drop_confirmed: bool,
    projected_items: tuple[Mapping[str, Any], ...],
    projected_sessions: int,
    features,
    budget,
) -> tuple[bool, str, bool, bool, int | None]:
    """Choose the build path and normalise an accessory-only request.

    Returns ``(resolver_enabled, session_type, minimum_session,
    minimum_accessories_only, minimum_target_minutes)``. The resolver is disabled for a
    week-level volume-drop build: that decision renames the session and rewrites its slots,
    which the resolver's evaluator correctly rejects as a replaced session, so the derived
    shape takes the fixed path instead.
    """
    # `required_minutes` is the caller's already-resolved target. Recomputing it here read the
    # store a second time and could disagree with the value the caller passed, which is the one
    # the build goes on to use.
    resolver_enabled = False
    if use_resolver is not False:
        resolver_enabled = store.resolver_settings.enabled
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
    if (
        resolver_enabled
        and not minimum_accessories_only
        and _drop_branch_applies(
            store,
            for_date=for_date,
            session_type=session_type,
            drop_confirmed=drop_confirmed,
            projected_items=projected_items,
            projected_sessions=projected_sessions,
            features=features,
            budget=budget,
        )
    ):
        # The volume-drop branch is a week-level decision, not an assignment choice. It renames
        # the session (technique, or volume_fill_<type>) and rewrites the slots, which the
        # resolver's evaluator correctly treats as an invalid assignment ("session_replaced").
        # A derived session takes the fixed path, exactly as it does when the resolver is
        # disabled, instead of failing the whole build.
        resolver_enabled = False
    return (
        resolver_enabled, session_type, minimum_session, minimum_accessories_only,
        minimum_target_minutes,
    )


def _build_with_resolver(
    store: StoreView | DocumentView,
    derived: DerivedInputs,
    *,
    for_date: str,
    session_type: str,
    document,
    thresholds,
    undulation,
    history,
    vbt,
    apply_selection: bool,
    selection_confirmed: bool,
    minimum_session: bool,
    minimum_target_minutes: int | None,
    minimum_include_main: bool,
    minimum_accessories_only: bool,
    technique_throttle: bool,
    technique_throttle_pattern: str | Sequence[str] | None,
    deload_decision,
    drop_confirmed: bool,
    top_set_intent: str | None,
    projected_items: tuple[Mapping[str, Any], ...],
    projected_sessions: int,
    config: ConfigBundle,
    features,
    budget,
    pending: list[Any],
) -> Prescription:
    """Build through the resolver, falling back to an accessory-only session if needed.

    The resolver owns candidate generation, bounded search and the final evaluation. When no
    automatic main lift exists, the fixed accessory-only shape is the deliberate fallback
    rather than a failed request.
    """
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
        config=config,
        features=features,
        budget=budget,
        derived=derived,
        pending=pending,
    )
    requested_type = session_type
    try:
        resolved = resolver.build_resolved(
            store.conn,
            for_date=for_date,
            session_type=session_type,
            inputs=options,
            store=store,
        )
    except resolver.ResolverBuildError as exc:
        if (
            exc.details.get("no_main_lift")
            and requested_type != minimum_session_mod.ACCESSORY_SESSION_TYPE
        ):
            return _accessory_fallback(
                store,
                derived,
                for_date=for_date,
                requested_session_type=requested_type,
                options=options,
                resolver_mod=resolver,
                session_types_body=config.session_types,
            )
        raise
    return resolved.prescription

def _reconcile_rust_top_set_groups(
    before_items: list[PrescriptionItem],
    after_items: list[PrescriptionItem],
    *,
    fallback_above_rir: int,
    backoff_percent: float,
    intent: str,
) -> tuple[list[PrescriptionItem], dict[str, Any] | None, set[str]]:
    """Reconcile Rust top-set groups with the Python injury/lift reducer.

    In the Python pipeline `_apply_injury_and_lift` runs *before* the
    top-set stage, so the structure is built from the reduced load/RIR:
    a one-step RIR rise is absorbed by the top-set ceiling (top RIR +1,
    capped; back-offs take the raised RIR) and a two-step rise keeps
    straight sets (`top_set.plan_top_set`). In the Rust path the groups
    already exist at conversion, so the same semantics are applied to
    them here: the reducer's summary load is the back-off load, never
    the top load, so leaving the groups untouched would prescribe the
    unreduced top set — the heaviest set of the session.

    Returns the reconciled items, a replacement top-set note when a
    structured item changed (else None), and the exercise ids whose
    load changed (their warm-up ramps are stale).
    """
    out: list[PrescriptionItem] = []
    note: dict[str, Any] | None = None
    changed: set[str] = set()
    for before, after in zip(before_items, after_items, strict=True):
        if after == before:
            out.append(after)
            continue
        if after.load_kg != before.load_kg or after.set_groups != before.set_groups:
            changed.add(after.exercise_id)
        if not before.set_groups:
            out.append(after)
            continue
        bump = (
            int(after.rir_target) - int(before.rir_target)
            if after.rir_target is not None and before.rir_target is not None
            else 0
        )
        factor = (
            after.load_factor / before.load_factor if before.load_factor else 1.0
        )
        increment = after.rounding_increment_kg
        if bump > 1 or after.sets != before.sets:
            # Straight sets, solved from the reduced e1RM at the raised
            # RIR — not from the back-off summary load, which is already
            # the back-off fraction of the top load.
            straight = after.load_kg
            if after.e1rm_kg and after.rir_target is not None:
                straight = loads.solve_load(
                    float(after.e1rm_kg) * factor,
                    int(after.reps_low),
                    int(after.rir_target),
                    increment,
                )
            intensity = (
                straight / float(after.e1rm_kg)
                if straight and after.e1rm_kg
                else after.intensity
            )
            out.append(replace(
                after, set_groups=(), load_kg=straight, intensity=intensity
            ))
            changed.add(after.exercise_id)
            note = {
                "status": "unsatisfied" if intent == "required" else "fallback",
                "reason_code": "blocked_by_design",
                "reason": (
                    "per-lift adjustment/injury ceiling lowered the working "
                    f"RIR by {bump} steps; straight sets"
                    if bump > 1
                    else "back flare held the primary lift; straight sets"
                ),
            }
            continue
        if bump == 1 and after.e1rm_kg:
            top, *rest = before.set_groups
            top_rir = min(
                int(top.rir_target or fallback_above_rir) + 1,
                int(fallback_above_rir),
            )
            top_load = loads.solve_load(
                float(after.e1rm_kg) * factor,
                int(after.reps_low),
                top_rir,
                increment,
            )
            backoff_load = loads.round_down(
                top_load * float(backoff_percent), increment
            )
            groups = (
                replace(top, load_kg=top_load, rir_target=top_rir),
                *(
                    replace(group, load_kg=backoff_load, rir_target=after.rir_target)
                    for group in rest
                ),
            )
            out.append(replace(after, set_groups=groups, load_kg=backoff_load))
        else:
            # No RIR rise (or no e1RM to re-solve from): scale every
            # group by the reducer's summary-load ratio, as the deload
            # reducer does, so no group keeps the unreduced load.
            ratio = (
                float(after.load_kg) / float(before.load_kg)
                if after.load_kg and before.load_kg
                else factor
            )
            groups = tuple(
                replace(
                    group,
                    load_kg=loads.round_down(
                        float(group.load_kg) * ratio, increment
                    ),
                    rir_target=(
                        min(int(group.rir_target) + bump, int(fallback_above_rir))
                        if bump == 1 and index == 0 and group.rir_target is not None
                        else after.rir_target
                        if bump == 1 and index > 0
                        else group.rir_target
                    ),
                )
                if group.load_kg not in (None, 0.0)
                else group
                for index, group in enumerate(before.set_groups)
            )
            summary_load = groups[-1].load_kg if groups else after.load_kg
            out.append(replace(after, set_groups=groups, load_kg=summary_load))
        changed.add(after.exercise_id)
        final = out[-1]
        if final.set_groups:
            note = {
                "status": "applied",
                "reason_code": "applied",
                "reason": "rust resolver top set + back-off set(s)",
                "top_set_rir": final.set_groups[0].rir_target,
                "top_set_load_kg": final.set_groups[0].load_kg,
                "backoff_load_kg": final.set_groups[-1].load_kg,
            }
    return out, note, changed


def _apply_rust_undulation(
    items: list[PrescriptionItem],
    context,
    template: templates.SessionTemplate,
    undulation: undulation_mod.Undulation,
    *,
    maximal_hinge_allowed: bool = False,
    config: ConfigBundle | None = None,
) -> tuple[list[PrescriptionItem], Mapping[str, str] | None, list[str], set[str]]:
    """Apply the DUP week scheme to converted Rust items (issue #88).

    Mirrors `_apply_undulation` applicability (power slots untouched,
    main/accessory layers, scheme fallback, maximal-hinge warning) and
    reads the same YAML config, but does not rebuild loads through the
    Python solver: the converted load already carries the core
    modifiers (flare/continuity) exactly once, so each load is rescaled
    from its own reps/RIR to the scheme reps at the same RIR via the
    e1RM identity. Sets, RIR, exercise choice and load factor stand;
    top-set groups rescale group-by-group with their reps updated.
    Bodyweight-total loads cannot rescale, so only their reps change.
    """
    if not undulation.enabled or not context.block_week_index:
        return items, None, [], set()
    week = int(context.block_week_index)
    plan = undulation.for_week(week)
    if not plan:
        return items, None, [], set()
    schemes = (
        schemes_mod.Schemes.from_document(config.schemes)
        if config is not None
        else schemes_mod.Schemes.load()
    )
    cycle_week = ((week - 1) % undulation.cycle_weeks) + 1
    power_ids = {
        exercise for slot in template.slots if slot.power for exercise in slot.exercises
    }

    out: list[PrescriptionItem] = []
    warnings: list[str] = []
    changed: set[str] = set()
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
        if name == "maximal" and item.essential and str(pattern) == "hinge":
            warnings.append(
                f"DEC-RESOLVER-04: maximal hinge allowed for {item.exercise_id}; "
                "the ordinal spinal cap is load-blind, so treat the exposure with care"
            )
        if (item.reps_low, item.reps_high) == (scheme.reps_low, scheme.reps_high):
            out.append(item)
            continue

        def scaled(load_kg, old_reps, rir_target, _item=item, _scheme=scheme):
            if (
                load_kg is None or load_kg <= 0 or rir_target is None
                or _item.load_basis == "bodyweight_total"
            ):
                return load_kg
            base_e1rm = e1rm_mod.epley_rir_adjusted(
                float(load_kg), int(old_reps), int(rir_target)
            )
            return loads.solve_load(
                base_e1rm, int(_scheme.reps_low), int(rir_target),
                _item.rounding_increment_kg,
            )

        groups = tuple(
            replace(
                group,
                reps_low=scheme.reps_low,
                reps_high=scheme.reps_high,
                load_kg=scaled(
                    group.load_kg, group.reps_low, group.rir_target
                ),
            )
            for group in item.set_groups
        )
        summary_load = (
            groups[-1].load_kg
            if groups
            else scaled(item.load_kg, item.reps_low, item.rir_target)
        )
        intensity = (
            summary_load / float(item.e1rm_kg)
            if summary_load and item.e1rm_kg
            else item.intensity
        )
        out.append(replace(
            item,
            reps_low=scheme.reps_low,
            reps_high=scheme.reps_high,
            load_kg=summary_load,
            set_groups=groups,
            intensity=intensity,
        ))
        changed.add(item.exercise_id)
    detail = ", ".join(f"{layer} {name}" for layer, name in plan.items())
    warnings.append(f"DUP week {cycle_week}: {detail}")
    return out, dict(plan), warnings, changed


def _build_with_rust(
    store: StoreView | DocumentView,
    derived: DerivedInputs,
    *,
    for_date: str,
    session_type: str,
    document,
    thresholds,
    history,
    vbt,
    apply_selection: bool,
    selection_confirmed: bool,
    minimum_session: bool,
    minimum_target_minutes: int | None,
    minimum_include_main: bool,
    minimum_accessories_only: bool,
    technique_throttle: bool,
    technique_throttle_pattern: str | Sequence[str] | None,
    deload_decision,
    deload_diagnostics: Mapping[str, Any] | None,
    drop_confirmed: bool,
    top_set_intent: str | None,
    projected_items: tuple[Mapping[str, Any], ...],
    projected_sessions: int,
    policy_result: Any | None,
    rust_seed: int | None,
    config: ConfigBundle,
    features,
    budget,
    pending: list[Any],
    required_minutes: int,
    owns_pending: bool,
    injury_config=None,
) -> Prescription:
    """Build through the flagged Rust prescriber (issue #80, next step 2).

    Export -> Rust CLI -> independent validity check -> conversion, then
    the Python-owned load reducers (per-lift adjustment/injury ceiling,
    technique throttle, minimum session, deload, time fit) and
    finalisation, so the result is an ordinary prescription. Modifier
    ownership (issue #88): the core owns flare/continuity; readiness
    is retired; taper only blocks top-set structure (exporter-resolved
    competition window); deload and per-lift/injury run here, exactly
    once, with their Python scope rules. Any Rust failure raises
    `ResolverBuildError`: there is deliberately no Python fallback and
    no accessory-only rescue. Selection and e1RM loads are Rust's; the
    reducers can only trim sets/loads, never change an exercise or
    raise a load.
    """
    from strength_coach.prescribe import generator, rust_prescriber
    from strength_coach.prescribe.resolver import ResolverBuildError

    settings = store.resolver_settings

    def unsupported(what: str) -> ResolverBuildError:
        return ResolverBuildError(
            "dispatch",
            f"rust resolver is enabled but {what} is not supported by the "
            "Rust prescriber in v1; disable the Rust resolver in "
            "Settings -> Resolver -> Rust resolver to use the Python resolver",
            details={"rust_failure": "unsupported", "unsupported": what},
        )

    if getattr(store, "conn", None) is None:
        raise unsupported("a document build with no database connection")
    if session_type not in templates.SESSION_TYPES or minimum_accessories_only:
        raise unsupported(f"session type {session_type!r} (accessory-only/minimum shape)")
    if apply_selection or selection_confirmed:
        raise unsupported("applying a stored selection")
    if projected_items or projected_sessions:
        raise unsupported("projected forecast items")
    if _drop_branch_applies(
        store,
        for_date=for_date,
        session_type=session_type,
        drop_confirmed=drop_confirmed,
        projected_items=projected_items,
        projected_sessions=projected_sessions,
        features=features,
        budget=budget,
    ):
        raise unsupported("the weekly volume-drop session shape")

    seed, seed_source = rust_prescriber.resolve_seed(
        rust_seed, settings.rust_seed_override
    )
    document_in = rust_prescriber.export_document(
        store.conn,
        store=store,
        for_date=for_date,
        session_type=session_type,
        seed=seed,
        top_set_intent=top_set_intent,
        deload_active=deload_decision is not None,
    )
    output = rust_prescriber.run_rust_cli(
        settings.rust_cli_path, settings.rust_timeout_seconds, document_in
    )

    template = templates.SessionTemplate.from_document(
        session_type, config.session_types
    )
    template_slots = {slot.id: slot for slot in template.slots}
    context = _build_rule_context(
        store, for_date=for_date, history=None, config=config, features=features
    )
    rule_document = document or load_document_text(config.rule_document)
    if policy_result is None:
        policy_result = evaluate(rule_document, context)
    decisions = policy_result.verdict("PRG-DP-001").details.get("decisions", {})
    resolved_thresholds = thresholds or features.thresholds
    registry = pattern_registry.registry_from_config(
        getattr(config, "patterns", None), entities=context.entities
    )

    def item_builder(slot_doc, exercise_id, order_index):
        scheme = slot_doc.get("scheme") or {}
        base_slot = template_slots.get(str(slot_doc["id"]))
        slot = templates.Slot(
            id=str(slot_doc["id"]),
            sets=int(scheme["sets"]),
            reps_low=int(scheme["reps_low"]),
            reps_high=int(scheme["reps_high"]),
            rir_low=scheme.get("rir_low"),
            rir_high=scheme.get("rir_high"),
            rest_s=scheme.get("rest_seconds"),
            essential=bool(slot_doc.get("essential")),
            load_source=str(scheme.get("load_source")),
            exercise=exercise_id,
            power=bool(scheme.get("power")),
            flare=base_slot.flare if base_slot is not None else None,
            quality_stop=scheme.get("quality_stop"),
        )
        item, item_warnings = build_item_from_store(
            derived, context, slot, order_index, resolved_thresholds,
            for_date, decisions, template, exercise_id=exercise_id,
            registry=registry,
        )
        # Ramp for the loads Python supplies (null Rust loads); a Rust
        # ramp overwrites it in conversion.
        item = replace(
            item, warmup=warmup.for_item(item, config=features.warmup)
        )
        return item, item_warnings

    converted = rust_prescriber.convert(
        document_in,
        output,
        item_builder=item_builder,
        require_can_do=settings.require_can_do,
    )
    items = list(converted.items)
    warnings = list(converted.warnings)
    fallback_level = "full"
    top_set_note = converted.top_set_note

    # Reporting stages the Python pipeline runs before building items
    # (issue #88 stage audit): same-date revision and the recovery
    # guard change no item, but their notes/warnings are consumed by
    # the web/coaching surfaces, so the Rust path reports them too.
    same_date_note = None
    same_date_sessions = derived.same_date_sessions
    if same_date_sessions is not None and not same_date_sessions.empty:
        same_date_note = {
            "session_ids": [str(value) for value in same_date_sessions["session_id"]],
            "session_types": [
                str(value) for value in same_date_sessions["session_type"]
            ],
        }
        warnings.insert(
            0,
            f"same-date session recorded on {for_date} "
            f"({', '.join(same_date_note['session_ids'])}); this plan is a revision "
            "and the date's recorded sets are excluded from week accounting",
        )
    guard_config = features.guard
    guard_config.validate_against(context.entities)
    guard_status = recovery_guard.status_from_sets(
        context.sets,
        for_date,
        entities=context.entities,
        config=guard_config,
        active_back=recovery_guard.active_back_symptom(
            context.symptom_level, context.symptom_on, for_date, guard_config
        ),
    )
    if guard_status.status != "clear":
        warnings.append(f"recovery guard: {guard_status.reason}")
    # Undulation (DUP) runs as a post-conversion reducer below
    # (owner decision, issue #88: DUP is always used). Plan/week are
    # resolved here for the notes; the reducer rescales converted
    # loads to the scheme reps without rebuilding through the Python
    # solver, so core modifiers are neither lost nor applied twice.
    undulation = features.undulation
    undulation_plan = (
        undulation.for_week(int(context.block_week_index))
        if undulation.enabled and context.block_week_index
        else None
    )
    undulation_week = (
        ((int(context.block_week_index) - 1) % undulation.cycle_weeks) + 1
        if undulation_plan and undulation.cycle_weeks and context.block_week_index
        else None
    )
    if (
        context.gap_days is not None
        and context.gap_days >= resolved_thresholds.continuity_medium_days
    ):
        warnings.append(
            f"MOD-GAP-001: {context.gap_days}-day gap; return-after-gap "
            "continuity is owned by the rust core modifier (python "
            "calibration relaxation not applied)"
        )

    def reconcile(before_items, after_items):
        nonlocal top_set_note
        reconciled, note, changed = _reconcile_rust_top_set_groups(
            list(before_items),
            list(after_items),
            fallback_above_rir=int(settings.top_set_fallback_above_rir),
            backoff_percent=float(settings.top_set_backoff_percent),
            intent=str(
                (document_in.get("constraints") or {})
                .get("top_set", {})
                .get("intent")
                or "preferred"
            ),
        )
        if note is not None:
            top_set_note = note
        if changed:
            reconciled = [
                replace(item, warmup=warmup.for_item(item, config=features.warmup))
                if item.exercise_id in changed
                else item
                for item in reconciled
            ]
        return reconciled

    # Undulation (DUP) first, mirroring the Python order (scheme
    # before injury/flare): reps move to the week's scheme and loads
    # rescale from the converted load, preserving core modifiers.
    # Warm-ups rebuild for changed loads; the top-set note follows
    # the rescaled groups.
    items, _dup_plan, dup_warnings, dup_changed = _apply_rust_undulation(
        items, context, template, undulation,
        maximal_hinge_allowed=features.maximal_hinge_allowed,
        config=config,
    )
    warnings.extend(dup_warnings)
    if dup_changed:
        items = [
            replace(item, warmup=warmup.for_item(item, config=features.warmup))
            if item.exercise_id in dup_changed
            else item
            for item in items
        ]
        structured = next((i for i in items if i.set_groups), None)
        if structured is not None and top_set_note is not None:
            top_set_note = {
                **top_set_note,
                "top_set_load_kg": structured.set_groups[0].load_kg,
                "backoff_load_kg": structured.set_groups[-1].load_kg,
            }
    before_injury = items

    # Per-lift adjustment + injury ceiling (issue #88): Python-owned,
    # absent from the core by design, and previously absent from this
    # path entirely — a triggered lift or an active injury ceiling
    # prescribed the unreduced Rust load. Run the same stage the
    # Python pipeline runs, immediately after conversion and before
    # VBT targets are conditioned on the final load, then reconcile
    # any Rust top-set groups with the reduced load/RIR.
    (
        items, injury, _blocked_volume, vbt_cal, fallback_level,
        _reduction_factors, lift_adjustment, _post_adjustment_rir,
        injury_warnings,
    ) = _apply_injury_and_lift_stage(
        derived, context, items, template, for_date, features, vbt,
        fallback_level, injury_config=injury_config,
    )
    warnings.extend(injury_warnings)
    items = reconcile(before_injury, items)

    # Back-flare stage (issue #88): the core flare modifier already
    # floors main/spinal RIR and scales those loads, so the Python
    # effort hold is a no-op review for covered items (never a second
    # cut); what the core does not own is the direct-erector dose
    # ceiling and the hold on essential items it did not floor. Run
    # the same stage, in the Python order, and reconcile groups.
    before_flare = items
    items, flare_note, _post_flare_rir, flare_warnings = _apply_back_flare_stage(
        context, items, template, resolved_thresholds, _post_adjustment_rir
    )
    warnings.extend(flare_warnings)
    items = reconcile(before_flare, items)

    # Automatic load-stack cap: the same 20% floor the Python pipeline
    # applies after injury/continuity, over the cumulative factor
    # (core flare/continuity x injury/lift here; decay is already in
    # the exported e1RM basis, so it is not in this factor).
    before_cap = items
    capped_items, stack_warnings = _cap_automatic_load_stack(
        tuple(items), floor=resolved_thresholds.automatic_load_stack_floor
    )
    warnings.extend(stack_warnings)
    items = reconcile(before_cap, list(capped_items))

    targeted_items, calibration_ids, vbt_note = _attach_vbt_targets(
        context, tuple(items), for_date, fallback_level,
        calibration=vbt_cal,
        vbt_settings=features.vbt, pending=pending,
    )
    items = list(targeted_items)

    # One-directional volume trims (issue #88), in the Python order.
    # Under-MEV is deliberately not run: it *adds* sets, which would
    # invalidate the core volume ledger/time estimate and re-add volume
    # the core band already accounted for. Exposure/MRV/spinal trims
    # only remove non-essential sets/exposures, so they preserve
    # semantics post-conversion (snapshot/ledger remain the core's
    # pre-trim record, as in the Python resolver path).
    profile = derived.profile or {}
    exposure_items, exposure_warnings, exposure_note = _apply_exposure_trim(
        context,
        tuple(items),
        for_date,
        enabled=bool(profile.get("exposure_trim_enabled")),
        report=derived.exposure_report,
        config=exposure_ratio_feature.ExposureConfig.from_document(
            config.exposure_ratio
        ),
    )
    items = list(exposure_items)
    warnings.extend(exposure_warnings)
    capped_volume, volume_cap_warnings, volume_note = _apply_volume_cap(
        context, tuple(items), for_date, config=features.volume
    )
    items = list(capped_volume)
    warnings.extend(volume_cap_warnings)
    spine_items, spine_warnings, spine_note = _apply_spinal_trim(
        context, tuple(items), for_date, rule_document
    )
    items = list(spine_items)
    warnings.extend(spine_warnings)
    under_mev_note: dict[str, Any] = {"applied": False}
    if features.volume.under_mev_enabled and features.volume.landmarks:
        under_mev_note = {
            "applied": False,
            "status": "not_applied",
            "reason": (
                "under-MEV set addition not run in the rust resolver path; "
                "the core volume band owns weekly volume"
            ),
        }

    items, technique_note, technique_warnings = _apply_technique_throttle_stage(
        context, items, technique_throttle, technique_throttle_pattern, config=config,
    )
    warnings.extend(technique_warnings)
    if technique_note and technique_note.get("applied"):
        # The throttle changed loads after the Rust ramp was computed;
        # rebuild ramps from the final loads like the Python path does.
        items = list(warmup.attach(tuple(items), config=features.warmup))

    constraint_report = _constraint_report(
        derived, [item.exercise_id for item in items], entities=context.entities
    )
    items, minimum_note, minimum_warnings = _apply_minimum_session_stage(
        context, items, rule_document, session_type, for_date, minimum_session,
        minimum_target_minutes, minimum_include_main, constraint_report,
        config=config,
    )
    warnings.extend(minimum_warnings)
    items, deload_note, fallback_level, deload_warnings = _apply_deload_stage(
        context, items, deload_decision, features, fallback_level,
    )
    warnings.extend(deload_warnings)
    items, time_fit_note, time_fit_warnings = _apply_time_fit_stage(
        items, required_minutes, constraint_report, config=config,
    )
    warnings.extend(time_fit_warnings)

    budget_config = replace(
        budget,
        set_accounting=features.volume.set_accounting,
        indirect_by_group=features.volume.indirect_by_group or {},
    )
    # Volume budget/compensation shaping is a deliberate drop: the core
    # owns weekly volume through its band/ledger selection, and the
    # Python stage moves/adds sets (compensation adds an exercise the
    # core never selected), which would invalidate the snapshot. The
    # enabled flags still travel in notes so the web volume panel and
    # compensation surface read the same keys as the Python path.
    budget_enabled = (
        bool(profile["volume_budget_enabled"])
        if "volume_budget_enabled" in profile
        else bool(getattr(budget, "enabled", True))
    )
    compensation_apply = bool(getattr(budget, "compensation_apply", False))
    budget_note = {
        "enabled": budget_enabled,
        "status": "not_applied" if budget_enabled else "disabled",
        "reason": (
            "volume budget shaping not run in the rust resolver path; "
            "the core volume band/ledger owns weekly volume"
        ),
    }
    compensation_note = {
        "status": "not_applied" if compensation_apply else "disabled",
        "reason": (
            "compensation slot not run in the rust resolver path; it adds "
            "an exercise the core did not select"
            if compensation_apply
            else "budget or compensation apply is off"
        ),
    }
    (
        items, issues, final_warnings, session_time, spinal_cap, volume_panel,
        load_stack, stress,
    ) = _finalize_prescription(
        store, context, items, session_type, rule_document, for_date, settings,
        injury, constraint_report, policy_result, required_minutes,
        time_fit_note, budget_note, budget_config, projected_items,
        projected_sessions, deload_diagnostics, config=config,
    )
    warnings.extend(final_warnings)
    for exercise_id, reason in constraint_report.vetoes:
        veto_issue = f"CONSTRAINT_VETO:{exercise_id}:{reason}"
        if veto_issue not in issues:
            issues.append(veto_issue)

    policy = generator._policy_for_store(store)
    catalogue_digest = resolver_policy.candidate_catalogue_digest(
        generator._candidate_catalogue_for(store, policy)
    )
    _generated_session, metadata = rust_prescriber.snapshot_and_metadata(
        document=document_in,
        converted=converted,
        for_date=for_date,
        session_type=session_type,
        seed=seed,
        seed_source=seed_source,
        template_digest=template.digest,
        policy_digest=policy.digest,
        catalogue_digest=catalogue_digest,
        cli_path=settings.rust_cli_path,
    )

    notes: dict[str, Any] = {
        "vbt": vbt_note,
        "per_lift_adjustment": lift_adjustment_feature.as_dict(lift_adjustment),
        "recent_stress": recent_stress_feature.as_dict(stress),
        "gap_days": context.gap_days,
        "gap_band": _gap_band(context.gap_days, resolved_thresholds),
        "injury_signal": injury.as_dict(),
        "policy_outcome": policy_result.outcome,
        "e1rm_window_days": resolved_thresholds.e1rm_window_days,
        "back_flare": bool(context.symptom_flare),
        "constraints": constraint_report.status,
        "session_type": session_type,
        "minimum_session": minimum_note,
        "technique_throttle": technique_note,
        "time_fit": time_fit_note,
        "top_set": top_set_note,
        "load_stack": load_stack,
        "session_time": session_time,
        "spinal_cap": spinal_cap,
        "volume_panel": volume_panel,
        "volume_ledger": converted.volume_ledger,
        "volume_budget": budget_note,
        "compensation": compensation_note,
        "under_mev": under_mev_note,
        "exposure_trim": exposure_note,
        "volume_management": volume_note,
        "spinal_trim": spine_note,
        "back_flare_review": flare_note,
        "continuity_calibration": {
            "status": "not_applied",
            "reason": (
                "rust core continuity owns return-after-gap scaling; the "
                "python calibration relaxation is not applied"
            ),
        },
        "undulation": dict(undulation_plan) if undulation_plan else {},
        "undulation_week": undulation_week,
        "recovery_guard": guard_status.as_dict(),
        "same_date_session": same_date_note,
        "drop": None,
        "drop_confirmed": bool(drop_confirmed),
        "selection": {"requested": False, "applied": False, "slots": []},
        "resolver": metadata,
    }
    if deload_note is not None:
        notes["deload"] = deload_note
    if deload_diagnostics is not None:
        notes["deload_evaluation"] = dict(deload_diagnostics)
    if converted.omitted_slots:
        # Label/cause exactly as Python's _modification_payload: the
        # injury-modified label only when an active injury link was
        # causal for an omission.
        causes = {str(row.get("cause") or "mixed") for row in converted.omitted_slots}
        injury_omitted = "injury" in causes
        cause = (
            "injury"
            if injury_omitted
            else (causes.pop() if len(causes) == 1 else "mixed")
        )
        key = "injury_modified" if injury_omitted else "modified_session"
        notes[key] = {
            "applied": True,
            "label": "Injury-modified session" if injury_omitted else "Modified session",
            "cause": cause,
            "omitted_slots": [dict(row) for row in converted.omitted_slots],
            "omitted_required_patterns": list(converted.omitted_required_patterns),
        }
        omitted_names = ", ".join(
            str(row.get("slot")) for row in converted.omitted_slots
        )
        prefix = "injury-modified" if injury_omitted else "modified"
        warnings.append(f"{prefix} session: omitted {omitted_names}")

    prescription = Prescription(
        for_date=for_date,
        session_type=session_type,
        fallback_level=fallback_level,
        rule_document_version=rule_document.version,
        items=tuple(items),
        warnings=tuple(dict.fromkeys(warnings)),
        issues=tuple(issues),
        calibration_ids=tuple(calibration_ids),
        notes=unfreeze(notes),
    )
    if owns_pending:
        for target in pending:
            persist_calibration(store.conn, target, for_date)
    return prescription


def _build_items_from_template(
    derived: DerivedInputs,
    context,
    template: templates.SessionTemplate,
    thresholds,
    for_date: str,
    decisions,
    selection_rows: dict[str, selection_mod.SlotSelection],
    selection_notes: list[dict],
    selection_confirmed: bool,
    registry=None,
) -> tuple[list[PrescriptionItem], list[str]]:
    """Build one item per template slot, applying and explaining confirmed selections.

    A class-C or unconfirmed class-B substitution is skipped with a warning rather than
    applied silently: the athlete sees why the planned lift stayed. A confirmed selection
    re-solves its load from the substitute's own history.
    """
    items: list[PrescriptionItem] = []
    item_warnings: list[str] = []
    chosen_alternatives: dict[str, str] = {}
    for slot in template.slots:
        group = template.group_of(slot.id)
        if group is not None:
            if group not in chosen_alternatives:
                # Fixed path: first usable alternative in config order.
                alternatives = dict(template.choose_one)[group]
                usable_alt = None
                for alt_id in alternatives:
                    alt_slot = next(
                        item for item in template.slots if item.id == alt_id
                    )
                    if registry is None or any(
                        registry.exercise_enabled(item, context.entities)
                        for item in alt_slot.exercises
                    ):
                        usable_alt = alt_id
                        break
                chosen_alternatives[group] = usable_alt or ""
                if usable_alt:
                    item_warnings.append(f"choose_one {group}: chose {usable_alt}")
                else:
                    item_warnings.append(
                        f"choose_one {group}: skipped; no usable alternative"
                    )
            if chosen_alternatives[group] != slot.id:
                continue
        if registry is not None:
            usable = [
                exercise_id for exercise_id in slot.exercises
                if registry.exercise_enabled(exercise_id, context.entities)
            ]
            if not usable:
                item_warnings.append(
                    f"{slot.id}: skipped; every permitted pattern is disabled"
                )
                continue
            if len(usable) != len(slot.exercises):
                slot = replace(
                    slot,
                    exercise=usable[0] if slot.exercise else None,
                    variants=tuple(usable) if slot.variants else (),
                )
        selected_row = selection_rows.get(slot.id)
        selected_exercise = None
        if selected_row is not None and selected_row.changed:
            if selected_row.comparison_class == "C":
                blocked = "different lift/load basis; never automatic"
            elif selected_row.comparison_class == "B" and not selection_confirmed:
                blocked = "near-comparable substitution requires confirmation"
            elif registry is not None and not registry.exercise_enabled(
                selected_row.suggested, context.entities
            ):
                blocked = "suggested exercise pattern is disabled"
            else:
                blocked = None
            if blocked is None:
                selected_exercise = selected_row.suggested
            else:
                item_warnings.append(
                    f"selection skipped for {slot.id}: {selected_row.suggested} "
                    f"({blocked})"
                )
                note = next(
                    (row for row in selection_notes if row["slot_id"] == slot.id), None
                )
                if note is not None:
                    note["blocked_reason"] = blocked
        item, slot_warnings = build_item_from_store(
            derived, context, slot, len(items), thresholds, for_date, decisions,
            template,
            exercise_id=selected_exercise,
            registry=registry,
        )
        if selected_exercise is not None:
            assert selected_row is not None
            item = replace(
                item,
                rationale_refs=item.rationale_refs + ("MOD-SELECT-001",),
            )
            note = next(
                (row for row in selection_notes if row["slot_id"] == slot.id), None
            )
            if note is not None:
                note["applied"] = True
            item_warnings.append(
                f"MOD-SELECT-001: {slot.id} selected {selected_exercise} "
                f"({selected_row.source}, {selected_row.comparison_class}); "
                f"load re-solved from its own history"
            )
        items.append(item)
        item_warnings.extend(slot_warnings)
    return items, item_warnings


def _apply_undulation_week(
    derived: DerivedInputs,
    context,
    items: list[PrescriptionItem],
    template: templates.SessionTemplate,
    thresholds,
    for_date: str,
    decisions,
    undulation,
    resolved,
    config: ConfigBundle | None = None,
) -> tuple[list[PrescriptionItem], Mapping[str, str] | None, list[str]]:
    """Apply the block's undulation week and return the resulting items and week plan."""
    undulation_warnings: list[str] = []
    dup_plan = None
    if undulation.enabled and context.block_week_index:
        undulated_items, dup_warnings, dup_plan = _apply_undulation(
            derived, context, tuple(items), template, thresholds, for_date, decisions, undulation,
            maximal_hinge_allowed=resolved.maximal_hinge_allowed,
            config=config,
        )
        items = list(undulated_items)
        undulation_warnings.extend(dup_warnings)
    return items, dup_plan, undulation_warnings


def _scheme_for_week(
    items, template: templates.SessionTemplate, dup_plan, resolved,
    config: ConfigBundle | None = None,
) -> str | None:
    """Pick the primary lift's scheme, falling back to strength when it cannot apply."""
    primary_scheme: str | None = None
    if dup_plan:
        primary_scheme = str(dup_plan.get("main") or "") or None
        if primary_scheme is not None:
            schemes = (
                schemes_mod.Schemes.from_document(config.schemes)
                if config is not None
                else schemes_mod.Schemes.load()
            )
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
    return primary_scheme


def _apply_injury_and_lift_stage(
    derived: DerivedInputs,
    context,
    items: list[PrescriptionItem],
    template: templates.SessionTemplate,
    for_date: str,
    resolved,
    vbt,
    fallback_level: str,
    *,
    injury_config=None,
):
    """Apply the injury ceiling and per-lift adjustment, returning their provenance.

    Injury status is computed before the per-lift adjustment because the ceiling needs it and
    the advisory warnings reuse it. Active injury owns *added* volume, not just load
    (DEC-INJURY-12), so the blocked volume keys travel with the items.
    """
    injury_warnings: list[str] = []
    # Injury status is needed for the injury ceiling, so compute it before applying the
    # per-lift adjustment. It is also used later for advisory warnings.
    injury = replace(derived.injury_signal, ramp_week=context.block_week_index)
    # Active injury owns *added* volume, not just load (DEC-INJURY-12): the budget and
    # under-MEV both skip a pattern whose direct links load an active region.
    blocked_volume = _active_injury_volume_keys(injury)
    vbt_cal = (
        vbt if vbt is not None else _calibration_for(context, for_date, resolved.vbt)
    )
    (adjusted_items, reduction_level, reduction_warnings, reduction_factors,
     lift_adjustment) = _apply_injury_and_lift(
        derived, context, tuple(items), for_date, injury, calibration=vbt_cal,
        injury_config=injury_config,
    )
    items = list(adjusted_items)
    if reduction_level == "fatigue_reduced":
        fallback_level = "fatigue_reduced"
    injury_warnings.extend(reduction_warnings)
    post_adjustment_primary_rir = _primary_rir(items, template.primary_exercise)
    return (
        items, injury, blocked_volume, vbt_cal, fallback_level, reduction_factors,
        lift_adjustment, post_adjustment_primary_rir, injury_warnings,
    )


def _apply_back_flare_stage(
    context,
    items: list[PrescriptionItem],
    template: templates.SessionTemplate,
    thresholds,
    post_adjustment_primary_rir,
):
    """Hold effort and cap erector dose for a recorded back flare.

    The effort hold runs after the per-lift adjustment; keeping it out of ``build_item`` stops
    a low-adjustment case from solving load at a harder RIR and then displaying a higher RIR
    (DEC-BACK-03). Only the mild level holds effort; both levels cap the erector dose.
    """
    flare_warnings: list[str] = []
    post_flare_primary_rir = post_adjustment_primary_rir
    flare_note: dict[str, list[str]] = {}
    if context.symptom_flare is True:
        # Effort hold runs after the per-lift adjustment; the erector dose ceiling follows it. Keeping the
        # hold out of build_item stops a low-adjustment case from solving load at a harder RIR
        # and then displaying a higher RIR (DEC-BACK-03).
        mild = int(context.symptom_level or 0) == 1
        adjusted_items, flare_hold = _apply_back_flare_effort(
            tuple(items), context, thresholds,
            target_rir=(thresholds.back_flare_mild_main_rir if mild else None),
        )
        items = list(adjusted_items)
        if mild:
            flare_dose = ()
        else:
            adjusted_items, flare_dose = _apply_back_flare_dose(tuple(items), context, thresholds)
            items = list(adjusted_items)
        held = list(flare_hold)
        reviewed = [item.exercise_id for item in items if item.flare == "reviewed"]
        parts = []
        if held:
            parts.append("held " + ", ".join(held))
        if flare_dose:
            parts.append("erector dose " + ", ".join(flare_dose))
        if reviewed:
            parts.append("reviewed unchanged " + ", ".join(reviewed))
        flare_warnings.append(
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
    return items, flare_note, post_flare_primary_rir, flare_warnings


def _apply_continuity_stage(
    context,
    items: list[PrescriptionItem],
    thresholds,
    resolved,
    fallback_level: str,
    reduction_factors,
):
    """Apply the layoff-continuity multiplier and return its calibration for the note.

    The continuity factor compares against the injury/per-lift factor instead of multiplying,
    so a layoff never compounds with an adjustment into a harsher session than intended.
    """
    continuity_warnings: list[str] = []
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
    adjusted_items, gap_level, gap_warnings, load_factors = _apply_continuity(
        context, tuple(items), thresholds, prior_factors=reduction_factors,
        calibration=continuity_cal,
    )
    items = list(adjusted_items)
    if gap_level == "fatigue_reduced":
        fallback_level = "fatigue_reduced"
    continuity_warnings.extend(gap_warnings)
    return items, fallback_level, continuity_cal, continuity_warnings


def _apply_top_set_stage(
    store: StoreView | DocumentView,
    profile: Mapping[str, Any],
    items: list[PrescriptionItem],
    template: templates.SessionTemplate,
    for_date: str,
    resolver_cfg,
    top_set_intent: str | None,
    deload_decision,
    base_primary_rir,
    post_adjustment_primary_rir,
    post_flare_primary_rir,
    primary_scheme: str | None,
    config: ConfigBundle | None = None,
) -> tuple[list[PrescriptionItem], dict[str, Any] | None, list[str]]:
    """Plan and apply the optional structured top set on the primary lift.

    The per-request intent overrides the settings profile and its committed default. The
    resolver policy is loaded only when a structure is actually requested, so "off" keeps the
    fixed path independent of resolver configuration.
    """
    top_set_warnings: list[str] = []
    top_set_note = None
    primary_item = next(
        (item for item in items if item.exercise_id == template.primary_exercise), None
    )
    # Per-request override, else the settings-profile value, else the committed default off.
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
            policy_data = (
                # The template and candidate-catalogue documents travel in the bundle, so a
                # requested top set parses the policy from the document rather than from disk.
                resolver_policy.ResolverPolicy.from_text(
                    config.resolver_policy,
                    entities=(
                        store.taxonomy.entities
                        if store.taxonomy is not None else None
                    ),
                    templates_body=config.session_types,
                    catalogue_document=config.variants,
                    patterns_document=config.patterns,
                )
                if config is not None else resolver_policy.ResolverPolicy.load()
            )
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
                top_set_warnings.append(f"top set: {top_plan.reason}")
            elif intent == "required" and top_plan.status == "unsatisfied":
                top_set_warnings.append(f"top set not applied: {top_plan.reason}")


    return items, top_set_note, top_set_warnings


def _apply_volume_stage(
    store: StoreView | DocumentView,
    derived: DerivedInputs,
    context,
    items: list[PrescriptionItem],
    template: templates.SessionTemplate,
    thresholds,
    decisions,
    for_date: str,
    session_type: str,
    requested_session_type: str,
    budget_config,
    drop_applied: bool,
    drop_plan,
    projected_items: tuple[Mapping[str, Any], ...],
    projected_sessions: int,
    blocked_volume,
) -> tuple[list[PrescriptionItem], dict[str, Any], dict[str, Any], list[str]]:
    """Apply the weekly volume budget and the compensation slot.

    The budget moves non-essential sets only, and a safety cut is skipped rather than re-added
    (MOD-VOL-003). In drop mode the volume_fill template is already target-built, so the
    budget is not applied twice. A synthetic (accessory-only) session has no catalogue
    template and is left to its own minimum-session rules.
    """
    volume_warnings: list[str] = []
    if drop_applied:
        budget_note = {"enabled": True, "status": "drop", "drop": drop_plan}
        compensation_note = {"status": "disabled", "reason": "drop mode"}
    elif session_type not in templates.SESSION_TYPES:
        # A synthetic session (accessory-only) is shaped by its own branch and has no catalogue
        # template, so the weekly budget, which is indexed by catalogue session type, cannot and
        # must not reshape it. Its minimum-session rules already own the volume.
        budget_note = {"enabled": False, "status": "derived"}
        compensation_note = {"status": "disabled", "reason": "derived session"}
    else:
        adjusted_items, budget_warnings, budget_note = volume_budget_mod.apply_from_store(
            tuple(items), store=store, context=context, for_date=for_date,
            session_type=requested_session_type, config=budget_config,
            projected_items=projected_items, projected_sessions=projected_sessions,
            blocked_volume=blocked_volume,
        )
        items = list(adjusted_items)
        volume_warnings.extend(budget_warnings)
        adjusted_items, compensation_warnings, compensation_note = _apply_compensation(
            store, derived, context, tuple(items), for_date=for_date,
            session_type=requested_session_type,
            template=template, thresholds=thresholds, decisions=decisions,
            budget_note=budget_note, config=budget_config,
            projected_items=projected_items,
            projected_sessions=projected_sessions,
            blocked_volume=blocked_volume,
        )
        items = list(adjusted_items)
        volume_warnings.extend(compensation_warnings)

    return items, budget_note, compensation_note, volume_warnings


def _apply_volume_trims(
    store: StoreView | DocumentView,
    derived: DerivedInputs,
    context,
    items: list[PrescriptionItem],
    for_date: str,
    document,
    resolved,
    blocked_volume,
    config: ConfigBundle | None = None,
) -> tuple[list[PrescriptionItem], dict[str, Any], list[str]]:
    """Run the ordered set-volume trims before validation.

    Under-MEV is first so a later trim cannot be re-added by it (DEC-VOLUME-33); the exposure
    trim skips anything under-MEV or the volume cap touched (DEC-EXPOSURE-02); and the spinal
    trim runs last because the cap is a veto on the week, not a target (MOD-SPINE-001).
    """
    trim_warnings: list[str] = []
    # The under-MEV progression must not re-add a set another rule removed in this session
    # (DEC-VOLUME-33); the injury/per-lift step only changes load, so nothing is skipped here.
    adjusted_items, under_warnings, under_note = _apply_under_mev(
        context, tuple(items), for_date, breaks=derived.declared_breaks,
        config=resolved.volume,
        blocked_volume=blocked_volume,
    )
    items = list(adjusted_items)
    trim_warnings.extend(under_warnings)
    # Off by default (DEC-EXPOSURE-02): the athlete enables the trim on the profile. It runs
    # after under-MEV so it cannot be re-added, and skips anything those two rules touched.
    profile = derived.profile or {}
    adjusted_items, exposure_warnings, exposure_note = _apply_exposure_trim(
        context, tuple(items), for_date, report=derived.exposure_report,
        enabled=bool(profile.get("exposure_trim_enabled")),
        skip=set(under_note.get("exercise_ids") or ()),
        config=(
            exposure_ratio_feature.ExposureConfig.from_document(config.exposure_ratio)
            if config is not None else None
        ),
    )
    items = list(adjusted_items)
    trim_warnings.extend(exposure_warnings)
    adjusted_items, volume_warnings, volume_note = _apply_volume_cap(
        context, tuple(items), for_date, config=resolved.volume
    )
    items = list(adjusted_items)
    trim_warnings.extend(volume_warnings)
    # Last set change before validation: the spinal cap is a veto on the week, and the
    # standard cycle sits exactly on it, so a non-essential exposure that pushes the week
    # over is removed rather than turned into a dead prescription (MOD-SPINE-001).
    adjusted_items, spine_warnings, spine_note = _apply_spinal_trim(
        context, tuple(items), for_date, document
    )
    items = list(adjusted_items)
    trim_warnings.extend(spine_warnings)

    return items, {
        "under_mev": under_note,
        "exposure_trim": exposure_note,
        "volume_management": volume_note,
        "spinal_trim": spine_note,
    }, trim_warnings


def _apply_technique_throttle_stage(
    context,
    items: list[PrescriptionItem],
    technique_throttle: bool,
    technique_throttle_pattern: str | Sequence[str] | None,
    config: ConfigBundle | None = None,
) -> tuple[list[PrescriptionItem], dict[str, Any] | None, list[str]]:
    """Apply the athlete-requested technique throttle to main work.

    This is a user request, so it runs after the automatic modifiers and compares with their
    cumulative load factor rather than multiplying on top. It must precede the ramp attach,
    which derives warm-up loads from the final top-set load.
    """
    technique_warnings: list[str] = []
    # MOD-TECH-001 is a user request, so it runs after the automatic modifiers and compares
    # with their cumulative load factor instead of multiplying on top. It must precede the
    # ramp attach, which derives warm-up loads from the final top-set load.
    technique_note = None
    if technique_throttle:
        throttle_cfg = (
            technique_throttle_mod.TechniqueThrottleConfig.from_document(config.technique_throttle)
            if config is not None
            else technique_throttle_mod.TechniqueThrottleConfig.load()
        )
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
            technique_warnings.append(
                f"MOD-TECH-001: user-declared technique throttle; {throttle['reason']}; "
                "this session only"
            )
        else:
            technique_warnings.append(f"MOD-TECH-001 not applied: {throttle['reason']}")
        technique_note = {
            key: value for key, value in throttle.items() if key != "items"
        }

    return items, technique_note, technique_warnings


def _warmup_and_constraints(
    derived: DerivedInputs,
    context,
    items: list[PrescriptionItem],
    template: templates.SessionTemplate,
    for_date: str,
    resolved,
) -> tuple[list[PrescriptionItem], Any, list[str]]:
    """Attach the ramp, then evaluate hard constraints and omit vetoed secondary lifts.

    The ramp is attached before a minimum session is estimated so warm-up cost is not hidden.
    Constraint evaluation happens before the optional minimum tier because a hard veto must
    refuse volume reduction, not hide it behind a non-executable prescription. A veto on the
    primary lift is kept as an issue: the primary is the scheduling identity.
    """
    constraint_warnings: list[str] = []
    # Attach the ramp before estimating a minimum session so its warm-up cost is not hidden.
    attached_items = warmup.attach(tuple(items), config=resolved.warmup)
    items = list(attached_items)

    # Constraint evaluation is needed before the optional minimum-session tier: a hard veto
    # must refuse volume reduction rather than hide it behind a non-executable prescription.
    constraint_report = _constraint_report(
        derived, [item.exercise_id for item in items], entities=context.entities,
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
            constraint_report = _constraint_report(
                derived, [item.exercise_id for item in items],
            )
            constraint_warnings.append(
                "CONSTRAINT_OMITTED: " + ", ".join(
                    f"{row['exercise_id']} ({row['reason']})" for row in omitted
                )
            )
    return items, constraint_report, constraint_warnings


def _apply_minimum_session_stage(
    context,
    items: list[PrescriptionItem],
    document,
    session_type: str,
    for_date: str,
    minimum_session: bool,
    minimum_target_minutes: int | None,
    minimum_include_main: bool,
    constraint_report,
    config: ConfigBundle | None = None,
) -> tuple[list[PrescriptionItem], dict[str, Any] | None, list[str]]:
    """Trim the session to the athlete's minimum time when it is not executable as planned.

    A hard constraint veto makes the reduction unavailable rather than hiding it behind a
    non-executable prescription. Load and RIR are never changed by this trim.
    """
    minimum_warnings: list[str] = []
    minimum_note: dict[str, Any] | None = None
    if minimum_session:
        minimum_cfg = (
            minimum_session_mod.MinimumSessionConfig.from_document(config.minimum_session)
            if config is not None
            else minimum_session_mod.MinimumSessionConfig.load()
        )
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
            minimum_warnings.append(f"MOD-MIN-001 not applied: {minimum_note['reason']}")
        else:
            result = minimum_session_mod.apply(
                tuple(items), target_minutes=target,
                include_main=minimum_include_main, config=minimum_cfg,
            )
            if result["applied"]:
                items = list(result["items"])
                minimum_warnings.append(
                    f"MOD-MIN-001: {result['status']}; {result['reason']}; "
                    "load and RIR unchanged"
                )
            else:
                minimum_warnings.append(
                    f"MOD-MIN-001 not applied: {result['status']}; {result['reason']}"
                )
            minimum_note = {
                key: value for key, value in result.items() if key != "items"
            }

    return items, minimum_note, minimum_warnings


def _apply_deload_stage(
    context,
    items: list[PrescriptionItem],
    deload_decision,
    resolved,
    fallback_level: str,
) -> tuple[list[PrescriptionItem], dict[str, Any] | None, str, list[str]]:
    """Apply a planned deload after the minimum-session trim and before final validation.

    A planned reduction must not restore work the minimum session removed (DEC-W3-02). Its
    load factor is compared with the item's current factor, including the technique throttle,
    never multiplied on top: otherwise a harder day could end up lighter.
    """
    deload_warnings: list[str] = []
    deload_note: dict[str, Any] | None = None
    if deload_decision is not None:
        primary = {
            item.exercise_id for item in items
            if context.entity(item.exercise_id).get("primary_compound", False)
        }
        adjusted_items, deload_warning, deload_note, deload_level = deload_mod.apply_items(
            tuple(items), deload_decision, config=resolved.deload,
            # Use the item's current factor, including technique throttle. Passing only the
            # adjustment/continuity map made a normal adjustment multiply technique x deload
            # while a low adjustment skipped technique, so a harder day could end up lighter.
            prior_load_factors={
                item.exercise_id: item.load_factor for item in items
            },
            primary_compounds=primary,
        )
        items = list(adjusted_items)
        if deload_warning:
            deload_warnings.append(deload_warning)
        if deload_note is not None:
            fallback_level = deload_level

    return items, deload_note, fallback_level, deload_warnings


def _apply_time_fit_stage(
    items: list[PrescriptionItem],
    required_minutes: int,
    constraint_report,
    *,
    config: ConfigBundle | None = None,
) -> tuple[list[PrescriptionItem], dict[str, Any], list[str]]:
    """Fit the session to the athlete's maximum time and describe what was removed."""
    minimum_document = config.minimum_session if config is not None else None
    minimum_cfg = (
        minimum_session_mod.MinimumSessionConfig.from_document(minimum_document)
        if minimum_document is not None
        else None
    )
    time_fit_warnings: list[str] = []
    planned_minutes = required_minutes
    if constraint_report.vetoes:
        time_fit_note = {
            "target_minutes": planned_minutes,
            "target_source": "athlete_profile.max_session_minutes",
            "before_minutes": minimum_session_mod.estimate_minutes(
                tuple(items), config=minimum_cfg
            ),
            "after_minutes": minimum_session_mod.estimate_minutes(
                tuple(items), config=minimum_cfg
            ),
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
            time_fit_warnings.append(f"MOD-TIME-001 not applied: {time_fit_note['reason']}")
    else:
        fit = time_fit_mod.apply(
            tuple(items), target_minutes=planned_minutes, config=minimum_cfg
        )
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
            time_fit_warnings.append(warning)
        elif fit["status"] == "partial":
            time_fit_warnings.append(
                f"MOD-TIME-001: {fit['reason']}; main lifts preserved, every set left is "
                "at its floor; load and RIR unchanged"
            )
        elif fit["status"] == "unavailable":
            time_fit_warnings.append(f"MOD-TIME-001 not applied: {fit['reason']}")

    return items, time_fit_note, time_fit_warnings


def _finalize_prescription(
    store: StoreView | DocumentView,
    context,
    items: list[PrescriptionItem],
    session_type: str,
    document,
    for_date: str,
    resolver_cfg,
    injury,
    constraint_report,
    policy_result,
    required_minutes: int,
    time_fit_note: dict[str, Any],
    budget_note: dict[str, Any],
    budget_config,
    projected_items: tuple[Mapping[str, Any], ...],
    projected_sessions: int,
    deload_diagnostics: Mapping[str, Any] | None,
    *,
    config: ConfigBundle | None = None,
):
    """Apply final provenance work and compute the read-only session panels.

    Structured items store the set-weighted intensity so the summary is not understated
    (DEC-RESOLVER-18); the injury signals stay advisory (DEC-INJURY-01); unrecorded athlete
    state is reported, never read as permission; and the spinal/volume panels are read-only
    projections for the UI and audit trail.
    """
    minimum_document = config.minimum_session if config is not None else None
    minimum_cfg = (
        minimum_session_mod.MinimumSessionConfig.from_document(minimum_document)
        if minimum_document is not None
        else None
    )
    final_warnings: list[str] = []
    planned_minutes = required_minutes
    resized_items, top_resize_warnings = _resize_top_set_groups(
        tuple(items), protect=resolver_cfg.top_set_protect_top_set
    )
    items = list(resized_items)
    final_warnings.extend(top_resize_warnings)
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
    load_stack = _load_stack(tuple(items))
    if load_stack:
        worst = load_stack[0]
        final_warnings.append(
            f"combined load reduction {worst['reduction_pct']:.1f}% on "
            f"{worst['exercise_id']} ({', '.join(worst['components'])}); "
            "the 20% cap covers the per-lift adjustment+continuity only, not e1RM decay or deload"
        )

    # Injury signals are context, never policy: a flaring region adds a warning naming the
    # lifts that load it, but never vetoes or edits a load (DEC-INJURY-01).
    final_warnings.extend(_injury_warnings(injury, tuple(items)))

    # Stored athlete state is applied deterministically: a hard constraint vetoes, a
    # suitability rating is surfaced. Unrecorded state is reported, never read as permission.
    if not constraint_report.recorded:
        final_warnings.append(
            "athlete state not recorded: constraints were not evaluated (they are unknown, "
            "not absent)"
        )
    final_warnings.extend(constraint_report.warnings)

    if session_type == minimum_session_mod.ACCESSORY_SESSION_TYPE:
        cap_cfg = (
            minimum_cfg
            if minimum_cfg is not None
            else minimum_session_mod.MinimumSessionConfig.load()
        )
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
            final_warnings.append(
                "MOD-MIN-001: accessory set cap applied after modifiers; "
                f"trimmed {', '.join(capped_ids)} to {cap_cfg.accessory_max_sets} set(s)"
            )

    issues = validate_prescription(tuple(items), context, document, session_type, for_date)
    for exercise_id, reason in constraint_report.vetoes:
        issues.append(f"CONSTRAINT_VETO:{exercise_id}:{reason}")

    for verdict in policy_result.unknowns:
        final_warnings.append(
            f"{verdict.rule_id} not assessable: missing {', '.join(verdict.missing_inputs)}"
        )

    # Advisory recent stress: visible context, never a load change (DEC-STRESS-01).
    stress_document = config.stress if config is not None else None
    stress_cfg = (
        recent_stress_feature.StressConfig.from_document(stress_document)
        if stress_document is not None
        else None
    )
    stress = recent_stress_feature.compute(
        context.sets, for_date, config=stress_cfg, entities=context.entities
    )
    final_warnings.extend(recent_stress_feature.advisories(
        stress, tuple(item.exercise_id for item in items), config=stress_cfg
    ))

    # The target is required from the profile. MOD-TIME-001 has already fitted the items;
    # a partial fit is the only case that can still be over target.
    estimated_minutes = minimum_session_mod.estimate_minutes(
        tuple(items), config=minimum_cfg
    )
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
        volume_panel = volume_budget_mod.week_panel_from_store(
            store, for_date, tuple(items), config=budget_config, session_type=session_type,
            projected_items=projected_items, projected_sessions=projected_sessions,
        )
    if deload_diagnostics is not None and deload_diagnostics.get("status") == "failed":
        failures = deload_diagnostics.get("failures") or []
        detail = "; ".join(
            str(item.get("error") or item.get("trigger") or "unknown")
            for item in failures
        ) or "the reactive trigger could not be evaluated"
        final_warnings.append(f"DELOAD-EVAL-FAILED: {detail}")
    return (
        items, issues, final_warnings, session_time, spinal_cap, volume_panel, load_stack,
        stress,
    )


def _budget_config(conn, for_date: str, config: ConfigBundle) -> volume_budget_mod.BudgetConfig:
    """Build the volume budget from the gathered documents plus the stored profile overlay."""
    return volume_budget_mod.BudgetConfig.from_document(
        config.volume,
        config.volume_indirect,
        profile_budget=settings_profile.budget_overrides(conn, for_date),
    )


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
    vbt: vbt_calibration.CalibrationResult | vbt_calibration.RecentCalibration | None = None,
    config: ConfigBundle | None = None,
    features: Any | None = None,
    budget: volume_budget_mod.BudgetConfig | None = None,
    pending: list[Any] | None = None,
    apply_selection: bool = False,
    selection_confirmed: bool = False,
    minimum_session: bool = False,
    minimum_target_minutes: int | None = None,
    minimum_include_main: bool = False,
    minimum_accessories_only: bool = False,
    technique_throttle: bool = False,
    technique_throttle_pattern: str | Sequence[str] | None = None,
    deload_decision: Any | None = None,
    deload_diagnostics: Mapping[str, Any] | None = None,
    drop_confirmed: bool = False,
    top_set_intent: str | None = None,
    use_resolver: bool | None = None,
    apply_drop: bool = True,
    projected_items: tuple[Mapping[str, Any], ...] = (),
    projected_sessions: int = 0,
    policy_result: Any | None = None,
    rust_seed: int | None = None,
) -> Prescription:
    """Generate the session for `for_date`.

    With `rust_resolver.enabled` on (and no explicit template /
    `use_resolver=False` internal build), generation runs the flagged
    Rust prescriber instead of the Python resolver and a Rust failure
    fails the build with no Python fallback (issue #80). Seed
    precedence: the UI seed override wins; otherwise a rebuild of the
    same date/type reuses the latest stored snapshot seed (looked up
    here, so web prescribe, CLI `--force`, the iOS plan worker and
    pre-generation all regenerate on the same draw); otherwise entropy
    is drawn per fresh prescribe. An explicit `rust_seed` overrides the
    stored lookup (tests/replay).

    `history`, `vbt`, `config`, `features` and `budget` are optional precomputed inputs for
    callers that build more than one prescription from the same past and settings (the programme
    forecast, the resolver's candidate evaluation): none of them change per entry, so recomputing
    them is waste. `features` and `budget` are derived from `config`; supplying them lets one
    resolver build share a single configuration read across every candidate. `pending` is the
    sink the build appends VBT calibration targets to; the outermost caller leaves it unset and
    this function persists them. On the resolver path candidate evaluations return their own
    calibration targets and the resolver merges them into this sink after the search.
    `use_resolver=None` follows the stored flag, `False` forces the fixed template path (used by
    the evaluator and forecast) and `True` requires the resolver.
    """
    config = config or load_config_bundle()
    if rust_seed is None and template is None and use_resolver is not False:
        # Regeneration seed reuse (issue #88): every production entry
        # point funnels through this adapter, so the stored-seed lookup
        # lives here rather than in each caller. Internal template
        # builds (evaluator, forecast) never reuse.
        from strength_coach.prescribe import rust_prescriber

        rust_seed = rust_prescriber.stored_seed_for(
            conn, for_date=for_date, session_type=session_type
        )
    store = StoreView.from_connection(
        conn, for_date, config=config, features=features, budget=budget,
    )
    owns_pending = pending is None
    pending = [] if pending is None else pending
    inputs = PrescriptionInputs(
        schema_version=SCHEMA_VERSION,
        for_date=for_date,
        session_type=session_type,
        history=_history_inputs(history, store),
        profile=gather.profile_inputs(store.conn, for_date),
        dated=gather.dated_state_inputs(store.conn, for_date),
        config=store.config,
        catalogue=gather.catalogue_inputs(),
        derived=gather.derived_inputs(
            store,
            window_days=(
                thresholds.e1rm_window_days
                if thresholds is not None
                else store.features.thresholds.e1rm_window_days
            ),
        ),
        document=document,
        thresholds=thresholds,
        undulation=undulation,
        vbt=vbt,
        template=template,
        apply_selection=apply_selection,
        selection_confirmed=selection_confirmed,
        minimum_session=minimum_session,
        minimum_target_minutes=minimum_target_minutes,
        minimum_include_main=minimum_include_main,
        minimum_accessories_only=minimum_accessories_only,
        technique_throttle=technique_throttle,
        technique_throttle_pattern=technique_throttle_pattern,
        deload_decision=deload_decision,
        deload_diagnostics=deload_diagnostics,
        drop_confirmed=drop_confirmed,
        top_set_intent=top_set_intent,
        use_resolver=use_resolver,
        apply_drop=apply_drop,
        projected_items=projected_items,
        projected_sessions=projected_sessions,
        rust_seed=rust_seed,
    )
    prescription = build_from_inputs(
        inputs, store=store, pending=pending, policy_result=policy_result,
    )
    if owns_pending:
        # The build computed the calibration rows; writing them is the adapter's job, and it
        # happens only after the build succeeded.
        for target in pending:
            persist_calibration(store.conn, target, for_date)
    return prescription


def _history_inputs(history: History | None, store: StoreView | DocumentView) -> Any:
    """The document's history half, reusing a caller's precomputed frame when given."""
    if history is not None:
        return HistoryInputs(sets=history.sets, sessions=history.sessions)
    return gather.history_inputs(store.conn)


_PRESCRIPTION_CACHE_VERSION = "prescription-result-v2"
_PRESCRIPTION_CACHE_MAX = 8
_PRESCRIPTION_CACHE: OrderedDict[
    tuple[str, str, str], tuple[Prescription, tuple[Any, ...]]
] = OrderedDict()
_PRESCRIPTION_CACHE_LOCK = threading.Lock()


def clear_prescription_cache() -> None:
    """Forget every built prescription held by this process's result cache.

    The cache is in-process only. Tests and benchmarks clear it so a repeated request is
    measured from the engine rather than as a hit.
    """
    with _PRESCRIPTION_CACHE_LOCK:
        _PRESCRIPTION_CACHE.clear()


def _prescription_cache_key(inputs: PrescriptionInputs) -> tuple[str, str, str]:
    """The content key for one built prescription: scheme, code version and document digest."""
    return (
        _PRESCRIPTION_CACHE_VERSION,
        __version__,
        inputs.digest(),
    )


def _cached_prescription(
    key: tuple[str, str, str],
) -> tuple[Prescription, tuple[Any, ...]] | None:
    """Return a cached build and move it to the most-recently-used end."""
    with _PRESCRIPTION_CACHE_LOCK:
        entry = _PRESCRIPTION_CACHE.get(key)
        if entry is not None:
            _PRESCRIPTION_CACHE.move_to_end(key)
        return entry


def _cache_prescription(
    key: tuple[str, str, str], entry: tuple[Prescription, tuple[Any, ...]],
) -> None:
    """Store one build in the bounded in-process cache."""
    with _PRESCRIPTION_CACHE_LOCK:
        _PRESCRIPTION_CACHE[key] = entry
        _PRESCRIPTION_CACHE.move_to_end(key)
        while len(_PRESCRIPTION_CACHE) > _PRESCRIPTION_CACHE_MAX:
            _PRESCRIPTION_CACHE.popitem(last=False)


def build_from_inputs(
    inputs: PrescriptionInputs,
    *,
    store: StoreView | DocumentView | None = None,
    pending: list[Any] | None = None,
    use_cache: bool = True,
    policy_result: Any | None = None,
) -> Prescription:
    """Build a prescription from the explicit input document.

    The document carries every dated fact, document and option the build reads, so this function
    needs no database, no `config/` directory and no clock. `store` is the read seam for the
    build's own queries and `pending` is the sink calibration targets are appended to; the
    adapter supplies both, and a caller that already holds a view can supply its own so one
    build shares a single configuration read.

    Every build, including a selection build, is memoised in this process by the document's
    versioned content digest plus the code version. A repeat returns the same frozen
    prescription and replays the calibration targets the miss produced; selection now reads
    only the gathered document, so its options are part of that content digest too. Pass
    `use_cache=False` for a fresh evaluation or a timing measurement.

    This is an internal seam, not a published contract: see `prescribe/inputs.py`.
    """
    if inputs.derived is None:
        raise ValueError(
            "build_from_inputs requires the derived block; gather it with "
            "gather.derived_inputs so the build reads no dated state of its own"
        )
    sink = [] if pending is None else pending
    before = len(sink)
    # An entropy-seeded Rust build must not be memoised: a repeat request
    # with identical inputs is a fresh prescribe and draws a fresh seed.
    # A stored/override seed is part of the input document, so those
    # builds cache (and reproduce) normally.
    if use_cache and inputs.rust_seed is None and inputs.template is None \
            and inputs.use_resolver is not False:
        settings = getattr(store, "resolver_settings", None)
        if settings is not None and settings.rust_enabled \
                and settings.rust_seed_override < 0:
            use_cache = False
    cache_key = None
    if use_cache:
        try:
            cache_key = _prescription_cache_key(inputs)
        except (TypeError, ValueError):
            # Caching is optional: an input the canonicaliser cannot describe still builds.
            cache_key = None
    if cache_key is not None:
        cached = _cached_prescription(cache_key)
        if cached is not None:
            prescription, targets = cached
            sink.extend(targets)
            return prescription
    taxonomy = exercises_mod.Taxonomy.from_document(
        inputs.catalogue.taxonomy,
        inputs.catalogue.overrides.get("taxonomy") or {},
    )
    base_view = (
        store
        if store is not None
        else DocumentView.from_inputs(inputs, taxonomy=taxonomy)
    )
    view = replace(base_view, taxonomy=taxonomy)
    prescription = _build_on_store(
        view,
        derived=inputs.derived,
        for_date=inputs.for_date,
        session_type=inputs.session_type,
        document=inputs.document,
        thresholds=inputs.thresholds,
        template=inputs.template,
        undulation=inputs.undulation,
        history=(
            None if inputs.history is None else History(
                sets=inputs.history.sets, sessions=inputs.history.sessions,
            )
        ),
        vbt=inputs.vbt,
        pending=sink,
        owns_pending=False,
        apply_selection=inputs.apply_selection,
        selection_confirmed=inputs.selection_confirmed,
        minimum_session=inputs.minimum_session,
        minimum_target_minutes=inputs.minimum_target_minutes,
        minimum_include_main=inputs.minimum_include_main,
        minimum_accessories_only=inputs.minimum_accessories_only,
        technique_throttle=inputs.technique_throttle,
        technique_throttle_pattern=inputs.technique_throttle_pattern,
        deload_decision=inputs.deload_decision,
        deload_diagnostics=inputs.deload_diagnostics,
        drop_confirmed=inputs.drop_confirmed,
        top_set_intent=inputs.top_set_intent,
        use_resolver=inputs.use_resolver,
        apply_drop=inputs.apply_drop,
        projected_items=inputs.projected_items,
        projected_sessions=inputs.projected_sessions,
        policy_result=policy_result,
        rust_seed=inputs.rust_seed,
    )
    if cache_key is not None:
        _cache_prescription(cache_key, (prescription, tuple(sink[before:])))
    return prescription


def build_from_view(
    store: StoreView | DocumentView,
    *,
    derived: DerivedInputs,
    for_date: str,
    session_type: str,
    template: templates.SessionTemplate | None = None,
    **options: Any,
) -> Prescription:
    """Build from an already-resolved view and derived block.

    This is the evaluator's and the replay path's entry point: unlike `build_prescription`, it
    gathers nothing, so a document view can drive it with no connection.
    """
    return _build_on_store(
        store,
        derived=derived,
        for_date=for_date,
        session_type=session_type,
        template=template,
        owns_pending=False,
        **options,
    )


def _build_rule_context(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    history: History | None,
    config: ConfigBundle,
    features: Any,
) -> RuleContext:
    """The rule context for a build's shared rule inputs.

    `_build_on_store` and the resolver both use this assembly so a policy result computed
    once for the finalists is evaluated against exactly the context each candidate would use.
    """
    return RuleContext.from_view(
        store,
        end=for_date,
        rep_ranges=templates.all_rep_ranges(body=config.session_types),
        history=history,
        spinal_cap=features.spinal_cap,
        spinal_costs=features.spinal_costs,
        entities=store.taxonomy.entities if store.taxonomy is not None else None,
        decay=e1rm_decay_feature.DecayConfig.from_document(config.decay),
    )


def evaluate_build_policy(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    history: History | None,
    document=None,
):
    """Evaluate the rule document once for a build's shared rule inputs.

    The resolver's finalist builds share one history, store view, date and rule document, so
    one evaluation serves every candidate. Callers pass the result through
    `EvaluationInputs.policy_result`; `_build_on_store` uses it instead of calling `evaluate`.
    """
    config = store.config
    features = store.features
    resolved_document = document or load_document_text(config.rule_document)
    context = _build_rule_context(
        store,
        for_date=for_date,
        history=history,
        config=config,
        features=features,
    )
    return evaluate(resolved_document, context)


def _build_on_store(
    store: StoreView | DocumentView,
    *,
    derived: DerivedInputs,
    for_date: str,
    session_type: str,
    document=None,
    thresholds: config_mod.Thresholds | None = None,
    template: templates.SessionTemplate | None = None,
    undulation: undulation_mod.Undulation | None = None,
    history: History | None = None,
    vbt: vbt_calibration.CalibrationResult | vbt_calibration.RecentCalibration | None = None,
    pending: list[Any] | None = None,
    owns_pending: bool = True,
    apply_selection: bool = False,
    selection_confirmed: bool = False,
    minimum_session: bool = False,
    minimum_target_minutes: int | None = None,
    minimum_include_main: bool = False,
    minimum_accessories_only: bool = False,
    technique_throttle: bool = False,
    technique_throttle_pattern: str | Sequence[str] | None = None,
    deload_decision: Any | None = None,
    deload_diagnostics: Mapping[str, Any] | None = None,
    drop_confirmed: bool = False,
    top_set_intent: str | None = None,
    use_resolver: bool | None = None,
    apply_drop: bool = True,
    projected_items: tuple[Mapping[str, Any], ...] = (),
    projected_sessions: int = 0,
    policy_result: Any | None = None,
    rust_seed: int | None = None,
) -> Prescription:
    """Build the prescription from a resolved view. The shared body of both entry points."""
    config = store.config
    injury_config = (
        injury_signal_mod.InjuryConfig.from_document(
            config.injuries, taxonomy=store.taxonomy
        )
        if config.injuries is not None
        else None
    )
    features = store.features
    budget = store.budget
    pending = [] if pending is None else pending
    required_minutes = derived.required_minutes
    # Flagged Rust prescriber (issue #80): server-side generation here;
    # amend substitution/addition has its own forced path in
    # `resolve_replacement` (issue #88 part B). Internal builds that
    # name a template or force use_resolver=False (evaluator
    # candidates, forecast) stay Python, which is also what keeps the
    # flag-off path byte-identical.
    if (
        store.resolver_settings.rust_enabled
        and use_resolver is not False
        and template is None
    ):
        return _build_with_rust(
            store,
            derived,
            for_date=for_date,
            session_type=session_type,
            document=document,
            thresholds=thresholds,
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
            deload_diagnostics=deload_diagnostics,
            drop_confirmed=drop_confirmed,
            top_set_intent=top_set_intent,
            projected_items=projected_items,
            projected_sessions=projected_sessions,
            policy_result=policy_result,
            rust_seed=rust_seed,
            config=config,
            features=features,
            budget=budget,
            pending=pending,
            required_minutes=required_minutes,
            owns_pending=owns_pending,
            injury_config=injury_config,
        )
    (
        resolver_enabled, session_type, minimum_session, minimum_accessories_only,
        minimum_target_minutes,
    ) = _resolve_build_mode(
        store,
        for_date=for_date,
        session_type=session_type,
        template=template,
        use_resolver=use_resolver,
        minimum_session=minimum_session,
        minimum_accessories_only=minimum_accessories_only,
        minimum_target_minutes=minimum_target_minutes,
        required_minutes=required_minutes,
        drop_confirmed=drop_confirmed,
        projected_items=projected_items,
        projected_sessions=projected_sessions,
        features=features,
        budget=budget,
    )
    if resolver_enabled:
        return _build_with_resolver(
            store,
            derived,
            for_date=for_date,
            session_type=session_type,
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
            config=config,
            features=features,
            budget=budget,
            pending=pending,
        )
    if minimum_accessories_only:
        raise ValueError(
            "accessories-only minimum session requires the resolver; "
            "disable the option or enable Settings -> Resolver"
        )
    resolved = features
    resolver_cfg = store.resolver_settings
    document = document or load_document_text(config.rule_document)
    thresholds = thresholds or resolved.thresholds
    assert thresholds is not None
    budget_config = replace(
        budget,
        set_accounting=resolved.volume.set_accounting,
        indirect_by_group=resolved.volume.indirect_by_group or {},
    )
    requested_session_type = session_type
    # A caller that supplies its own template has already shaped the session (the resolver's
    # candidate evaluation and the accessory-only fallback). Applying the drop branch there would
    # rename the session inside the evaluation and make every candidate infeasible, and it cannot
    # even load the synthetic accessory template.
    drop_plan: Mapping[str, Any] = {"applied": False}
    if apply_drop and session_type in templates.SESSION_TYPES:
        drop_plan = volume_budget_mod.plan_drop_from_store(
            store, for_date, session_type, config=budget_config, confirmed=drop_confirmed,
            projected_items=projected_items, projected_sessions=projected_sessions,
        )
    drop_applied = bool(drop_plan.get("applied"))
    if drop_applied:
        session_type = str(drop_plan["session_type"])
        template = drop_plan["template"]
    elif template is None:
        template = templates.SessionTemplate.from_document(
            session_type, config.session_types,
        )
    assert template is not None
    undulation = undulation or resolved.undulation

    context = _build_rule_context(
        store, for_date=for_date, history=history, config=config, features=resolved,
    )
    if policy_result is None:
        policy_result = evaluate(document, context)
    elif policy_result.document_version != document.version:
        raise ValueError(
            "precomputed policy result belongs to a different rule document version"
        )
    decisions = policy_result.verdict("PRG-DP-001").details.get("decisions", {})
    # The resolved guard carries any profile "recovery_guard.override" on top of the
    # config document; rebuilding from config.guard here would silently drop it.
    guard_config: recovery_guard.RecoveryGuardConfig = resolved.guard
    guard_config.validate_against(context.entities)
    guard_active_back = recovery_guard.active_back_symptom(
        context.symptom_level, context.symptom_on, for_date, guard_config,
    )
    guard_status = recovery_guard.status_from_sets(
        context.sets, for_date, entities=context.entities, config=guard_config,
        active_back=guard_active_back,
    )

    items: list[PrescriptionItem] = []
    warnings: list[str] = []
    same_date_sessions = derived.same_date_sessions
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
    if guard_status.status != "clear":
        warnings.append(f"recovery guard: {guard_status.reason}")
    selection_rows: dict[str, selection_mod.SlotSelection] = {}
    selection_notes: list[dict] = []
    if apply_selection:
        selected = store.selection(context, session_type)
        selection_rows = {row.slot_id: row for row in selected}
        selection_notes = [row.as_dict() for row in selected]

    items, item_warnings = _build_items_from_template(
        derived, context, template, thresholds, for_date, decisions,
        selection_rows, selection_notes, selection_confirmed,
        registry=pattern_registry.registry_from_config(
            getattr(config, "patterns", None), entities=context.entities
        ),
    )
    warnings.extend(item_warnings)
    items, dup_plan, undulation_warnings = _apply_undulation_week(
        derived, context, items, template, thresholds, for_date, decisions, undulation,
        resolved, config=config,
    )
    warnings.extend(undulation_warnings)
    base_primary_rir = _primary_rir(items, template.primary_exercise)
    primary_scheme = _scheme_for_week(items, template, dup_plan, resolved, config=config)
    (
        items, injury, blocked_volume, vbt_cal, fallback_level,
        reduction_factors, lift_adjustment, post_adjustment_primary_rir,
        injury_warnings,
    ) = _apply_injury_and_lift_stage(
        derived, context, items, template, for_date, resolved, vbt, "full",
        injury_config=injury_config,
    )
    warnings.extend(injury_warnings)
    items, flare_note, post_flare_primary_rir, flare_warnings = _apply_back_flare_stage(
        context, items, template, thresholds, post_adjustment_primary_rir,
    )
    warnings.extend(flare_warnings)
    items, fallback_level, continuity_cal, continuity_warnings = _apply_continuity_stage(
        context, items, thresholds, resolved, fallback_level, reduction_factors,
    )
    warnings.extend(continuity_warnings)
    capped_items, stack_warnings = _cap_automatic_load_stack(
        tuple(items), floor=thresholds.automatic_load_stack_floor
    )
    items = list(capped_items)
    warnings.extend(stack_warnings)

    items, top_set_note, top_set_warnings = _apply_top_set_stage(
        store, derived.profile or {}, items, template, for_date, resolver_cfg,
        top_set_intent, deload_decision,
        base_primary_rir, post_adjustment_primary_rir, post_flare_primary_rir,
        primary_scheme, config=config,
    )
    warnings.extend(top_set_warnings)
    items, budget_note, compensation_note, volume_warnings = _apply_volume_stage(
        store, derived, context, items, template, thresholds, decisions, for_date,
        session_type,
        requested_session_type, budget_config, drop_applied, drop_plan,
        projected_items, projected_sessions, blocked_volume,
    )
    warnings.extend(volume_warnings)
    targeted_items, calibration_ids, vbt_note = _attach_vbt_targets(
        context, tuple(items), for_date, fallback_level,
        calibration=vbt_cal, vbt_settings=resolved.vbt, pending=pending,
    )
    items = list(targeted_items)

    items, trim_notes, trim_warnings = _apply_volume_trims(
        store, derived, context, items, for_date, document, resolved, blocked_volume,
        config=config,
    )
    warnings.extend(trim_warnings)
    under_note = trim_notes["under_mev"]
    exposure_note = trim_notes["exposure_trim"]
    volume_note = trim_notes["volume_management"]
    spine_note = trim_notes["spinal_trim"]
    items, technique_note, technique_warnings = _apply_technique_throttle_stage(
        context, items, technique_throttle, technique_throttle_pattern, config=config,
    )
    warnings.extend(technique_warnings)
    items, constraint_report, constraint_warnings = _warmup_and_constraints(
        derived, context, items, template, for_date, resolved,
    )
    warnings.extend(constraint_warnings)
    items, minimum_note, minimum_warnings = _apply_minimum_session_stage(
        context, items, document, session_type, for_date, minimum_session,
        minimum_target_minutes, minimum_include_main, constraint_report, config=config,
    )
    warnings.extend(minimum_warnings)
    items, deload_note, fallback_level, deload_warnings = _apply_deload_stage(
        context, items, deload_decision, resolved, fallback_level,
    )
    warnings.extend(deload_warnings)
    items, time_fit_note, time_fit_warnings = _apply_time_fit_stage(
        items, required_minutes, constraint_report, config=config,
    )
    warnings.extend(time_fit_warnings)
    (
        items, issues, final_warnings, session_time, spinal_cap, volume_panel, load_stack,
        stress,
    ) = _finalize_prescription(
        store, context, items, session_type, document, for_date, resolver_cfg, injury,
        constraint_report, policy_result, required_minutes, time_fit_note,
        budget_note, budget_config, projected_items, projected_sessions,
        deload_diagnostics, config=config,
    )
    warnings.extend(final_warnings)
    prescription = Prescription(
        for_date=for_date,
        session_type=session_type,
        fallback_level=fallback_level,
        rule_document_version=document.version,
        items=tuple(items),
        warnings=tuple(warnings),
        issues=tuple(issues),
        calibration_ids=tuple(calibration_ids),
        # The document's containers are frozen; the prescription is stored as JSON, so the
        # notes boundary hands every carried value over as plain data (see `unfreeze`).
        notes=unfreeze({
            # VBT now attaches a real target where the calibration is trustworthy, and says so
            # when it is not. The upgrade path (per-rep velocity loss, individual load-velocity
            # profiles) is recorded in docs/technical/features/VBT-CALIBRATION.md.
            "vbt": vbt_note,
            "recent_stress": recent_stress_feature.as_dict(stress),
            "per_lift_adjustment": lift_adjustment_feature.as_dict(lift_adjustment),
            "undulation_week": (
                ((int(context.block_week_index) - 1) % undulation.cycle_weeks) + 1
                if dup_plan and undulation is not None and undulation.cycle_weeks
                and context.block_week_index is not None else None
            ),
            "undulation": dict(dup_plan) if dup_plan else {},
            "gap_days": context.gap_days,
            "gap_band": _gap_band(context.gap_days, thresholds),
            "continuity_calibration": (
                continuity_cal.as_dict() if continuity_cal is not None else None
            ),
            "injury_signal": injury.as_dict(),
            "policy_outcome": policy_result.outcome,
            "e1rm_window_days": thresholds.e1rm_window_days,
            "back_flare": bool(context.symptom_flare),
            "back_flare_review": flare_note,
            "same_date_session": same_date_note,
            "constraints": constraint_report.status,
            "session_type": session_type,
            "under_mev": under_note,
            "exposure_trim": exposure_note,
            "recovery_guard": guard_status.as_dict(),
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
        }),
    )
    if owns_pending:
        # The build computed the calibration rows; writing them is the adapter's job, and it
        # happens only after the build succeeded.
        for target in pending:
            persist_calibration(store.conn, target, for_date)
    return prescription


# Lifts whose velocity signal is not trustworthy enough to prescribe from (docs/technical/features/VBT-EVIDENCE.md).
# Empty: the owner rejected the earlier hex-bar exclusion, so the trap bar is now eligible for a
# target like every other calibrated lift. The hook stays so a future exclusion is one edit here
# instead of a change to _attach_vbt_targets, and the plan note still reports anything withheld.
VBT_UNRELIABLE: set[str] = set()


def _constraint_report(
    derived: DerivedInputs, exercise_ids: list[str], *, entities=None
) -> Any:
    """The constraint report from the document's stored rules and ratings."""
    return constraints_mod.evaluate_from_records(
        derived.constraints, derived.constraints_ratings, exercise_ids, entities=entities,
    )


def _reset_weeks(breaks: Sequence[Mapping[str, Any]], for_date: str,
                 weeks: int) -> tuple[int, ...]:
    """ISO weeks to reset the under-MEV clock: declared breaks/deloads in the window."""
    end = cast(pd.Timestamp, pd.Timestamp(for_date))
    current = cast(pd.Timestamp, end.normalize()) - pd.Timedelta(days=end.weekday())
    start = current - pd.Timedelta(weeks=max(1, weeks) - 1)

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
        begins = cast(pd.Timestamp, max(start, cast(pd.Timestamp, pd.Timestamp(str(row["starts_on"])))))
        finish = min(end, cast(pd.Timestamp, pd.Timestamp(str(row["ends_on"]))))
        if finish < begins:
            continue
        cursor = cast(pd.Timestamp, begins.normalize() - pd.Timedelta(days=begins.weekday()))
        while cursor <= finish:
            out.add(int(cursor.isocalendar()[1]))
            cursor = cast(pd.Timestamp, cursor + pd.Timedelta(days=7))
    return tuple(sorted(out))

def _apply_under_mev(
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    for_date: str,
    *,
    breaks: Sequence[Mapping[str, Any]] = (),
    config: volume_feature.VolumeConfig | None = None,
    skip: Collection[str] = (),
    blocked_volume: Mapping[str, str] | None = None,
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...], dict]:
    """Add one accessory set to a pattern that has been below MEV for the configured window.

    Main lifts are intentionally excluded: this is a small accessory progression, not a
    licence to raise the primary strength dose. The MRV cap runs afterwards and can still
    remove a set if the result would exceed the ceiling.

    `skip` names items a safety modifier already reduced this session. An earlier set cut is
    a recovery valve, so the progression must not undo it (DEC-VOLUME-33); the pattern stays
    under target for that week instead. `blocked_volume` maps a pattern to the active region
    whose direct links load it; those patterns get no added set (DEC-INJURY-12).
    """
    cfg = config if config is not None else volume_feature.VolumeConfig.load()
    if not cfg.under_mev_enabled or not cfg.landmarks:
        return items, (), {"applied": False}
    # A plan on a date with a recorded session is a revision: the date's work is what the
    # plan replaces, so it must not count as completed accessory volume (DEC-VOLUME-32).
    report = volume_feature.compute(
        context.prior_to(for_date).sets, on_date=for_date,
        config=replace(cfg, window_weeks=cfg.under_mev_weeks),
        reset_weeks=_reset_weeks(breaks, for_date, cfg.under_mev_weeks) if breaks else (),
        entities=context.entities,
    )
    # Status is judged on the landmark group, so the key to act on is the group, not the
    # raw pattern a row happens to name (DEC-VOLUME-05).
    under = {
        str(row.get("group") or volume_feature.volume_target_key(row["pattern"]))
        for row in report["patterns"] if row["status"] == "under"
    }
    blocked_injury: list[dict[str, str]] = []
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
        if blocked_volume and key in blocked_volume:
            blocked_injury.append({"key": key, "region": blocked_volume[key]})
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
    warnings: tuple[str, ...] = ()
    if changed:
        warnings = (
            "MOD-VOL-002: under-MEV accessory progression: " + ", ".join(changed),
        )
    if blocked_injury:
        warnings += (
            "MOD-INJURY-001: no added volume on "
            + ", ".join(
                f"{row['key']} ({row['region'].replace('_', ' ')})"
                for row in blocked_injury
            ),
        )
    return tuple(out), warnings, {
        "applied": bool(changed), "changes": changed, "exercise_ids": changed_ids,
        "injury_blocked": blocked_injury,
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
    cfg = config if config is not None else volume_feature.VolumeConfig.load()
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
        mrv = int(landmark[3])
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
        trial_cost = _week_spinal(rule, context, tuple(items[i] for i in trial), for_date)[1]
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


def _active_injury_volume_keys(
    signal: injury_signal_mod.InjurySignal,
) -> dict[str, str]:
    """Volume-pattern keys that must not receive *added* sets while a region is active.

    Direct links only. A lift may load a region indirectly and still be trained, but an active
    region must not have its weekly volume raised: the load ceiling and MOD-BACK-001 control
    effort and erector dose, never the set count. The weekly budget's top-up and the under-MEV
    progression both read this map and skip a blocked pattern (DEC-INJURY-12); *trimming* a
    pattern is still allowed.

    The low back is included here, unlike the load ceiling: this lever adds volume, which is
    exactly what an active back should not receive.

    Returns pattern key -> the region that blocks it. Deterministic: the signal preserves
    configuration order, so the first active region naming a key wins.
    """
    blocked: dict[str, str] = {}
    for region in signal.regions:
        if region.status != injury_signal_mod.STATUS_ACTIVE:
            continue
        for exercise_id in region.direct_exercises:
            if str(exercise_id).startswith("pattern:"):
                key = volume_feature.volume_target_key(str(exercise_id).split(":", 1)[1])
            else:
                key = volume_budget_mod.pattern_key(str(exercise_id))
            if key and str(key) in volume_budget_mod.MANAGED_KEYS:
                blocked.setdefault(str(key), region.region)
    return blocked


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
    derived: DerivedInputs,
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    for_date: str,
    injury,
    *,
    calibration: vbt_calibration.CalibrationResult | vbt_calibration.RecentCalibration | None = None,
    injury_config=None,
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
        entities=context.entities,
    )
    prepared: dict[str, tuple[float, float, int, float]] = {}
    for item in items:
        entity = (context.entities or {}).get(item.exercise_id, {})
        ceiling = load_guard.injury_ceiling_from_signal(
            item.exercise_id, entity, signal=injury, config=injury_config,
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
    items: tuple[PrescriptionItem, ...], *, floor: float,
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
            f"automatic load stack capped at {(1.0 - floor) * 100:.0f}% reduction: "
            + ", ".join(dropped)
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
    if calibrated and calibration is not None:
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
    result, item, primary, for_date: str, ids: list[str],
    *, policy: Mapping[str, Any] | None = None, pending: list[Any],
):
    """Freeze the calibration target for every other rep count the prescription allows.

    The primary target is the lowest allowed rep count the calibration resolves (DEC-VBT-16),
    so a 3-5 prescription carries targets at 3 and 5 instead of only at its first rep count and
    a 5-rep set is not excluded as a rep mismatch even where the calibration measured rep 5
    directly (DEC-VBT-11). Each rep count is resolved through the same ladder as the primary
    target, so nothing is extrapolated here: a rep count with no target of its own has no entry,
    and the comparison reports that rather than inventing a number. A pooled model already
    covers the range through its rep term and needs no vector.
    """
    low, high = int(item.reps_low), int(item.reps_high)
    reasons = getattr(result, "notes", None) or {}
    if high <= low or _pooled_covers(primary, item):
        return (), ()
    entries = []
    for reps in range(low, high + 1):
        if reps == int(primary.rep_count):
            continue
        target = result.lookup(item.exercise_id, reps)
        if target is None:
            continue
        value, entry_low, entry_high, basis = _target_values(target, item)
        pending.append(target)
        calibration_id = calibration_id_for(target, for_date)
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
    # The rep counts this prescription allows that the calibration could not cover, with the
    # reason, so the report can say why rather than only that no target exists.
    unavailable = []
    for reps in range(low, high + 1):
        if result.lookup(item.exercise_id, reps) is not None:
            continue
        note = reasons.get((str(item.exercise_id), int(reps)))
        if note:
            unavailable.append({"rep_count": int(reps), **note})
    return tuple(entries), tuple(unavailable)


def _calibration_for(
    context: RuleContext, for_date: str, settings: VbtSettings,
) -> vbt_calibration.CalibrationResult | vbt_calibration.RecentCalibration:
    """Calibrate on the recent window with the profile's gates (DEC-VBT-15)."""
    return vbt_calibration.calibrate_recent(
        context.sets,
        for_date,
        window_days=settings.window_days,
        params=settings.calibration_params(),
        entities=context.entities,
    )


def _lowest_resolved_target(result, item):
    """The lowest allowed rep count with a calibrated target.

    The lowest rep count is preferred so the common case at ``reps_low`` is unchanged. When
    that bucket has no target yet, a target at a higher allowed rep count still belongs in the
    plan (DEC-VBT-16); returning None only when the whole range is unresolved keeps the engine
    from dropping a usable target because the bottom of the range is sparse.
    """
    for reps in range(int(item.reps_low), int(item.reps_high) + 1):
        target = result.lookup(item.exercise_id, reps)
        if target is not None:
            return target
    return None


def _attach_vbt_targets(
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    for_date: str,
    fallback_level: str,
    *,
    calibration: vbt_calibration.CalibrationResult | vbt_calibration.RecentCalibration | None = None,
    vbt_settings: VbtSettings | None = None,
    pending: list[Any],
) -> tuple[tuple[PrescriptionItem, ...], tuple[str, ...], dict[str, Any]]:
    """Attach velocity targets from the per-lift calibration, when it is trustworthy.

    Each target is appended to `pending` rather than written: the core computes the id and the
    row, and the adapter persists them once the build succeeds (or, on the resolver path, once
    the outermost build finishes).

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
    The primary target is the lowest allowed rep count the calibration resolves, so a missing
    target at the bottom of the range does not hide targets the range has higher up
    (DEC-VBT-16).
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
        target = _lowest_resolved_target(result, item)
        if target is None:
            out.append(item)
            continue
        value, low, high, basis = _target_values(target, item)
        pending.append(target)
        calibration_id = calibration_id_for(target, for_date)
        ids.append(calibration_id)
        per_rep, unavailable = _rep_targets(
            result, item, target, for_date, ids, policy=policy, pending=pending,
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
                    unavailable=unavailable,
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


def calibration_id_for(target, for_date: str) -> str:
    """The content-addressed id of one calibration target on one build date.

    The id covers every piece of target provenance, not only the numeric median and sample
    size: a lift target and a family target with coincidentally equal numbers are different
    objects. It is a pure function of the target, so the core can cite an id it will not
    itself persist.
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
    return "vbt-" + hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def calibration_row(target, for_date: str) -> dict[str, Any]:
    """The append-only row for one target; the adapter writes it, the core only describes it."""
    return dict(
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


def persist_calibration(conn, target, for_date: str) -> str:
    """Ensure the target's append-only row exists and return its id.

    Writing is the adapter's job: a build computes the id and the row, and this is what puts
    it in the store. The existence check keeps the append idempotent across a retried build.
    """
    calibration_id = calibration_id_for(target, for_date)
    existing = conn.execute(
        "SELECT 1 FROM vbt_calibration WHERE calibration_id = ?", (calibration_id,)
    ).fetchone()
    if existing is None:
        repositories.append_calibration(
            conn, calibration_id=calibration_id, **calibration_row(target, for_date),
        )
    return calibration_id


def _apply_undulation(
    derived: DerivedInputs,
    context: RuleContext,
    items: tuple[PrescriptionItem, ...],
    template: templates.SessionTemplate,
    thresholds: config_mod.Thresholds,
    for_date: str,
    decisions: Mapping[str, Any],
    undulation: undulation_mod.Undulation,
    *,
    maximal_hinge_allowed: bool = False,
    config: ConfigBundle | None = None,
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

    schemes = (
        schemes_mod.Schemes.from_document(config.schemes)
        if config is not None
        else schemes_mod.Schemes.load()
    )
    cycle_week = ((week - 1) % undulation.cycle_weeks) + 1
    registry = (
        pattern_registry.registry_from_config(
            getattr(config, "patterns", None), entities=context.entities
        )
        if config is not None
        else None
    )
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
        rebuilt, _ = build_item_from_store(
            derived, context, slot, item.order_index, thresholds, for_date, decisions, template,
            registry=registry,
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
    store: StoreView | DocumentView,
    derived: DerivedInputs,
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
    projected_items=(),
    projected_sessions=0,
    blocked_volume=None,
):
    """Apply the selected 9b compensation slot. Only a real, executable load is added.

    `blocked_volume` maps a pattern to the active region whose direct links load it. The slot
    is additive like the budget top-up and under-MEV, so a blocked pattern is never a receiver:
    the simulation skips it and tries the next eligible one (DEC-INJURY-13). Without this gate
    compensation could re-add volume the injury had just refused.
    """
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
            "key": volume_budget_mod.pattern_key(
                item.exercise_id, context.entities
            ),
        }
        for item in items
    ]
    data = volume_budget_mod.report_from_store(
        store, for_date, config=config, session_type=session_type,
        projected_items=projected_items, projected_sessions=projected_sessions,
    )
    projected = volume_budget_mod.projection(
        data["completed"],
        volume_budget_mod.pattern_sets(rows, entities=context.entities),
        [entry["sets"] for entry in data["future"]],
    )
    selection = volume_budget_mod.simulate_compensation(
        session_type=session_type,
        rows=rows,
        completed=data["completed"],
        effective=data["effective_targets"],
        projected=projected,
        config=config,
        blocked_volume=blocked_volume,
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
    registry = pattern_registry.registry_from_config(
        getattr(config, "patterns", None), entities=context.entities
    )
    item, slot_warnings = build_item_from_store(
        derived, context, slot, len(items), thresholds, for_date, decisions, template,
        exercise_id=exercise_id,
        registry=registry,
    )
    if item.load_kg is None or item.unknown_load_reason is not None:
        # Retry with the e1RM basis so a manual e1RM can satisfy 9b.
        if str(slot.load_source) != "e1rm":
            retry_slot = replace(slot, load_source="e1rm")
            retry, retry_warnings = build_item_from_store(
                derived, context, retry_slot, len(items), thresholds, for_date, decisions,
                template,
                exercise_id=exercise_id,
                registry=registry,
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


def _resolve_item_load(
    derived: DerivedInputs,
    context: RuleContext,
    exercise_id: str,
    slot: templates.Slot,
    thresholds: config_mod.Thresholds,
    for_date: str,
    decisions: Mapping[str, Any],
    *,
    bodyweight: bool,
    power_exercise: bool,
    effective_rir,
    flare: str,
    quality_stop: str | None,
) -> tuple:
    """Resolve one item's load from e1RM or working history, with its provenance.

    Every branch returns an explicit unknown rather than a guessed load: no recent e1RM falls
    back to the last working load (visible in the warning), bodyweight work starts at 0, and
    power work is never load-progressed. The returned refs and e1RM fields feed the item's
    rationale so the athlete can see which rule chose the number.
    """
    load_warnings: list[str] = []
    increment = thresholds.increment_for(exercise_id)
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
                load_warnings.append(
                    f"{exercise_id}: bodyweight; progress by reps or sets, not load"
                )
        else:
            load = None
            unknown_reason = (
                f"{exercise_id}: bodyweight load_source on a non-bodyweight exercise"
            )
    elif slot.load_source == "e1rm":
        found = _latest_load_base(derived, context, exercise_id, for_date,
                                  thresholds.e1rm_window_days,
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
                load_warnings.append(
                    f"{exercise_id}: no e1RM in the last "
                    f"{thresholds.e1rm_window_days} days; reused the last working load"
                )
        else:
            e1rm_kg = found.kg
            ref = found.ref
            decayed = found.decayed
            coverage = found.coverage
            decay_factor = found.decay
            e1rm_for_intensity = e1rm_kg
            e1rm_source_sets = coverage
            e1rm_ref = ref
            e1rm_quality = found.quality
            e1rm_age_days = found.age_days
            if coverage == 1:
                load_warnings.append(
                    f"{exercise_id}: e1RM source has one eligible set; confidence limited"
                )
            elif coverage is not None and thresholds.e1rm_source == config_mod.E1RM_MEDIAN:
                # Say what the estimate summarised: a median is not a single stored set, and
                # the cited reference names only the most recent contributor.
                load_warnings.append(
                    f"{exercise_id}: e1RM is the median of {coverage} sets over up to "
                    f"{thresholds.e1rm_robust_window_days} days"
                )
            load = loads.solve_load(e1rm_kg, slot.reps_low, effective_rir, increment)
            refs = ("PRG-RIR-001", ref)
            if decayed:
                refs += ("MOD-E1RM-DECAY-001",)
                load_warnings.append(
                    f"{exercise_id}: e1RM is old; decayed for the load basis "
                    f"({e1rm_kg:g} kg effective)"
                )
            if ref.startswith("e1rm_override:"):
                load_warnings.append(
                    f"{exercise_id}: using a manual e1RM override ({e1rm_kg:g} kg)"
                )
            advisory = _e1rm_plausibility(
                context, exercise_id, e1rm_kg, for_date, thresholds,
            )
            if advisory:
                load_warnings.append(advisory)
    else:
        found = _last_working_set(context, exercise_id)
        if found is None and bodyweight:
            # Bodyweight work needs no history to start: week 1 of an erector ramp is
            # bodyweight by definition, so prescribing 0 is correct, not a guess.
            load = 0.0
            refs = ()
            load_warnings.append(f"{exercise_id}: no history; starting at bodyweight")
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
                load_warnings.append(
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
        load_warnings.append(f"{exercise_id}: power work — {quality_stop}")

    if flare == "hold":
        refs = refs + ("MOD-BACK-001",)
        if context.symptom_on:
            refs = refs + (f"symptom:{context.symptom_on}",)

    return (
        load, refs, unknown_reason, e1rm_source_sets, e1rm_for_intensity, e1rm_ref,
        e1rm_quality, e1rm_age_days, decayed, decay_factor, load_warnings,
    )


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
    exercise_id: str | None = None,
) -> tuple[PrescriptionItem, tuple[str, ...]]:
    """Build one item from a slot, solving its load from stored history.

    Kept separate from the loop so callers can rebuild a single item without re-deriving loads
    themselves; every caller must use the same solver as the deterministic path, or the two
    would drift.
    """
    view = StoreView.from_connection(conn, for_date)
    return build_item_from_store(
        gather.derived_inputs(view, window_days=thresholds.e1rm_window_days),
        context, slot, index, thresholds, for_date, decisions, template,
        exercise_id=exercise_id,
        registry=pattern_registry.registry_from_config(
            getattr(view.config, "patterns", None), entities=context.entities
        ),
    )


def build_item_from_store(
    derived: DerivedInputs,
    context: RuleContext,
    slot: templates.Slot,
    index: int,
    thresholds: config_mod.Thresholds,
    for_date: str,
    decisions: Mapping[str, Any],
    template: templates.SessionTemplate,
    *,
    exercise_id: str | None = None,
    registry: pattern_registry.PatternRegistry | None = None,
) -> tuple[PrescriptionItem, tuple[str, ...]]:
    """`build_item`, reading through the store view.

    `registry` is the gathered pattern registry (power family +
    quality-stop wording from `config/patterns.v1.yaml`); callers that
    already hold the build's config snapshot pass it so a snapshot
    replay reads its own document. Without one, the shipped YAML is
    loaded — code compiles in no pattern set or wording either way.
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
    if registry is None:
        registry = pattern_registry.PatternRegistry.load(
            entities=context.entities
        )
    # Power-family work is never load-progressed, even when an item is
    # rebuilt through a generic slot. The family check (YAML registry)
    # is the backstop; the template slot also flags its own power work.
    power_exercise = bool(slot.power) or registry.is_power_pattern(
        str(props.get("pattern")) if props.get("pattern") else None
    )
    effort_model = "quality" if power_exercise else "rir"
    quality_stop = (
        str(slot.quality_stop or registry.quality_stop_default)
        if power_exercise
        else None
    )
    flare = _resolve_flare_policy(slot, props, power_exercise, context)
    # Back-flare effort is applied after the per-lift adjustment so its RIR bump cannot make the
    # pre-adjustment load basis harder than the shown final set (DEC-BACK-03).
    effective_rir = None if power_exercise else slot.rir_low
    (
        load, refs, unknown_reason, e1rm_source_sets, e1rm_for_intensity, e1rm_ref,
        e1rm_quality, e1rm_age_days, decayed, decay_factor, load_warnings,
    ) = _resolve_item_load(
        derived, context, exercise_id, slot, thresholds, for_date, decisions,
        bodyweight=bodyweight,
        power_exercise=power_exercise,
        effective_rir=effective_rir,
        flare=flare,
        quality_stop=quality_stop,
    )
    warnings.extend(load_warnings)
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


def _resolve_replacement_rust(
    conn,
    *,
    context: RuleContext,
    resolved: Any,
    settings: Any,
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
    props: Mapping[str, Any],
) -> tuple[PrescriptionItem, tuple[str, ...], dict[str, Any]]:
    """Flag-on substitution/addition through the Rust core (issue #88 B).

    The core load-solves the one forced exercise (flare/continuity
    modifiers included, exactly as generation); failure raises
    `ResolverBuildError` with no Python fallback. What remains
    Python-owned is the same back-flare stage generation runs after
    conversion: the effort hold is a max-RIR floor, so for an item the
    core already floored it reviews unchanged and never cuts twice,
    while a hold case the core does not cover (mild flare on a spinal
    accessory, high-fatigue-spinal with no spinal cost) is still held;
    the direct-erector dose ceiling is a Python reducer the core does
    not own, applied here as in generation (full flare only — a mild
    flare holds effort and does not cap dose; with the current injury
    links a direct-erector pick under an active flare refuses earlier
    as injury-excluded, so the dose binds only if those links or the
    taxonomy change). Warm-ups rebuild only
    if that stage moved the load/sets. VBT attaches to the final load
    through the same code as the Python path, so a substituted lift
    with a trustworthy calibration keeps its target and a stale one
    is never carried across.
    """
    from strength_coach.prescribe import rust_prescriber

    store = StoreView.from_connection(conn, for_date)
    entity = props
    if store.taxonomy is not None:
        entity = store.taxonomy.entities.get(exercise_id, props)
    registry = pattern_registry.registry_from_config(
        getattr(store.config, "patterns", None),
        entities=(
            store.taxonomy.entities if store.taxonomy is not None else None
        ),
    )
    power = registry.is_power_pattern(
        str(entity.get("pattern")) if entity.get("pattern") else None
    )
    slot = templates.Slot(
        id=f"swap-{order_index}",
        sets=int(sets),
        reps_low=int(reps_low),
        reps_high=int(reps_high),
        rir_low=rir_target,
        rir_high=rir_target,
        rest_s=rest_s,
        essential=bool(essential),
        load_source="e1rm",
        exercise=exercise_id,
        power=power,
    )
    item, warnings = rust_prescriber.resolve_forced_exercise(
        conn,
        store=store,
        settings=settings,
        for_date=for_date,
        session_type=session_type,
        exercise_id=exercise_id,
        sets=int(sets),
        reps_low=int(reps_low),
        reps_high=int(reps_high),
        rir_target=rir_target,
        rest_s=rest_s,
        essential=bool(essential),
        order_index=int(order_index),
        entity=entity,
        flare_policy=_resolve_flare_policy(slot, entity, power, context),
    )
    if context.symptom_flare is True:
        mild = int(context.symptom_level or 0) == 1
        items, _ = _apply_back_flare_effort(
            (item,), context, resolved.thresholds,
            target_rir=(
                resolved.thresholds.back_flare_mild_main_rir if mild else None
            ),
        )
        if not mild:
            items, _ = _apply_back_flare_dose(
                items, context, resolved.thresholds
            )
        if items[0] != item:
            items = (
                replace(
                    items[0],
                    warmup=warmup.for_item(items[0], config=resolved.warmup),
                ),
            )
        item = items[0]
    pending: list[Any] = []
    items, _, vbt_note = _attach_vbt_targets(
        context, (item,), for_date, "full",
        calibration=_calibration_for(context, for_date, resolved.vbt),
        vbt_settings=resolved.vbt,
        pending=pending,
    )
    for target in pending:
        persist_calibration(conn, target, for_date)
    return items[0], warnings, vbt_note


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

    With `rust_resolver.enabled` on, the forced exercise is load-solved
    by the Rust core instead (issue #88 part B) and any failure raises
    `ResolverBuildError` — no Python fallback. Flag off, the Python
    solver below is byte-identical to before.
    """
    resolved = settings_profile.feature_settings(conn, for_date)
    template = templates.SessionTemplate.load(session_type)
    context = RuleContext.from_store(
        conn, end=for_date, rep_ranges=template.rep_ranges()
    )
    props = context.entity(exercise_id)
    from strength_coach.prescribe.resolver_settings import ResolverSettings

    resolver_settings = ResolverSettings.load(conn, for_date)
    if resolver_settings.rust_enabled:
        return _resolve_replacement_rust(
            conn,
            context=context,
            resolved=resolved,
            settings=resolver_settings,
            for_date=for_date,
            session_type=session_type,
            exercise_id=exercise_id,
            sets=sets,
            reps_low=reps_low,
            reps_high=reps_high,
            rir_target=rir_target,
            rest_s=rest_s,
            essential=essential,
            order_index=order_index,
            props=props,
        )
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
    pending: list[Any] = []
    items, _, vbt_note = _attach_vbt_targets(
        context, (item,), for_date, "full",
        calibration=_calibration_for(context, for_date, resolved.vbt),
        vbt_settings=resolved.vbt,
        pending=pending,
    )
    for target in pending:
        persist_calibration(conn, target, for_date)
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
        when = cast(pd.Timestamp, history["date"].max())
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
    return e1rm_decay_feature.factor(age_days, getattr(context, "decay", None))


def _latest_load_base(
    derived: DerivedInputs, context: RuleContext, exercise_id: str, for_date: str,
    window_days: int,
    *,
    source: str = config_mod.E1RM_BEST_USABLE,
    robust_window_days: int = 28,
) -> e1rm_source_feature.LoadBaseEstimate | None:
    """Adapter around the pure load-base selector.

    The selector owns the algorithm; this function owns the store lookup and the engine's
    continuity-aware decay.
    """
    override = override_in_force(
        derived.e1rm_overrides, derived.e1rm_withdrawals, exercise_id, for_date,
    )
    return e1rm_source_feature.select_load_base(
        context.sets,
        exercise_id=exercise_id,
        for_date=for_date,
        window_days=window_days,
        robust_window_days=robust_window_days,
        source=source,
        override=override,
        decay_factor=lambda age: _e1rm_decay(context, age),
        history_equivalents=exercises_mod.history_equivalents(
            exercise_id, entities=context.entities
        ),
    )


def _latest_e1rm(
    conn, context: RuleContext, exercise_id: str, for_date: str, window_days: int,
    *,
    source: str = config_mod.E1RM_BEST_USABLE,
    robust_window_days: int = 28,
) -> tuple[float, str, bool, bool, int | None, float] | None:
    """Compatibility wrapper returning the engine's original tuple shape."""
    view = StoreView.from_connection(conn, for_date)
    estimate = _latest_load_base(
        gather.derived_inputs(view, window_days=window_days),
        context,
        exercise_id,
        for_date,
        window_days,
        source=source,
        robust_window_days=robust_window_days,
    )
    if estimate is None:
        return None
    return (
        estimate.kg,
        estimate.ref,
        False,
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
) -> str | None:
    """An advisory when the load base sits far above this lift's recent typical estimate.

    Advisory, never policy: it changes no load, no set and no verdict — the precedent is the
    injury and recent-stress signals (DEC-INJURY-01, DEC-STRESS-01). It catches a *single-point*
    error in the load base: a measured override set far above history, a best-of-window estimate
    after a config flip, or a median that had to fall back to the older window. It is
    deliberately blind to a systematic bias in the whole e1RM distribution, because that cannot
    be seen in the distribution itself; there is no measured-test correction in force.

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
        frame["exercise_id"].isin(
            exercises_mod.history_equivalents(exercise_id, entities=context.entities)
        )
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
    allowed = thresholds.plausibility_max_above_reference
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
        context.sets["exercise_id"].isin(
            exercises_mod.history_equivalents(exercise_id, entities=context.entities)
        )
        & context.sets["is_working_set"]
        & context.sets["load_kg"].notna()
    ]
    if usable.empty:
        return None
    usable = cast(pd.DataFrame, usable)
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
    if document is None:
        from strength_coach.rules import loader as rules_loader

        document = rules_loader.load_document()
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
    cfg = config if config is not None else exposure_ratio_feature.ExposureConfig.load()
    found = report
    if found is None:
        raise ValueError("exposure trim needs the gathered exposure report")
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

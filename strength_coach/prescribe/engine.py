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
from dataclasses import dataclass, replace
from typing import Any, Protocol, cast

import numpy as np
import pandas as pd

from strength_coach import __version__, settings_profile
from strength_coach.domain import e1rm as e1rm_mod
from strength_coach.domain.symptoms import flare_severity
from strength_coach.features import continuity_calibration, recovery_guard, vbt_calibration
from strength_coach.features import deload as deload_feature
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
from strength_coach.prescribe import flare as flare_mod
from strength_coach.prescribe import gather, load_guard, loads, resolver_policy, templates, warmup
from strength_coach.prescribe import minimum_session as minimum_session_mod
from strength_coach.prescribe import schemes as schemes_mod
from strength_coach.prescribe import selection as selection_mod
from strength_coach.prescribe import technique_throttle as technique_throttle_mod
from strength_coach.prescribe import time_fit as time_fit_mod
from strength_coach.prescribe import top_set as top_set_mod
from strength_coach.prescribe import undulation as undulation_mod
from strength_coach.prescribe import volume_budget as volume_budget_mod
from strength_coach.prescribe.canonical import canonical_json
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
from strength_coach.prescribe.models import (
    Prescription,
    PrescriptionItem,
    VbtTarget,
    group_payload,
)
from strength_coach.prescribe.store_view import DocumentView, StoreView
from strength_coach.rules import History, RuleContext, evaluate, registry
from strength_coach.rules import policy as policy_mod
from strength_coach.rules.loader import load_document_text
from strength_coach.rules.registry import WEEKLY_SPINAL_CAP
from strength_coach.store import queries, repositories
from strength_coach.utils import exercise_collections, pattern_registry
from strength_coach.utils import exercises as exercises_mod

RULE_REF_RE = re.compile(r"^(PRG|MOD)(?:-[A-Z0-9]+)+-\d{3}$")
# The only remaining load cap is the injury ceiling and the per-lift adjustment.


class CoreSpinalWeek(Protocol):
    """The core's final weekly spinal exposure (schema v27, #153).

    Structural so the engine need not import the prescriber adapter:
    `rust_prescriber.SpinalWeek` satisfies it. When present,
    finalisation and validation render the descriptive block and
    `SPINAL_CAP` issue from these facts and never re-derive the
    week in Python."""

    @property
    def week(self) -> str: ...

    @property
    def cost(self) -> float: ...

    @property
    def cap(self) -> float: ...

    @property
    def mix(self) -> tuple[tuple[str, int], ...]: ...


def _spinal_cap_block(week: str, cost: float, cap: float) -> dict[str, Any]:
    """The descriptive `spinal_cap` note shape, from judged facts."""
    return {
        "week": week,
        "cost": cost,
        "cap": cap,
        "headroom": round(cap - cost, 2),
        "at_cap": abs(cost - cap) < 1e-9,
        "over_cap": cost > cap,
    }


def _spinal_cap_issue(
    week: str, cost: float, cap: float, mix: Mapping[str, int],
) -> str | None:
    """The `SPINAL_CAP` executability issue, or None within cap.

    Names the exposures: "move one of these" is actionable, "over
    the cap" is not."""
    if cost <= cap:
        return None
    composition = ", ".join(f"{ex} x{n}" for ex, n in sorted(mix.items()))
    return (
        f"SPINAL_CAP:{week}:cost {cost:g} exceeds cap {cap:g}"
        + (f" ({composition})" if composition else "")
    )


def _main_exercise(template) -> str | None:
    """The primary-role slot's default/selected lift; detection is by role."""
    main = template.main_slot
    return main.default_exercise if main is not None else None


def _normalise_slot_defaults(template, registry, entities):
    """Fill a disabled/missing fixed-path default from enabled collection members.

    The default is the fixed-template/display choice only. Normalising it
    before the stage pipeline keeps top-set/session-main facts aligned with
    the exercise the fixed path will actually use when the configured default
    is missing or its pattern is disabled.
    """
    slots = []
    for slot in template.slots:
        default = slot.default_exercise
        if registry is None or (
            default is not None and registry.exercise_enabled(default, entities)
        ):
            slots.append(slot)
            continue
        usable = [
            exercise_id for exercise_id in slot.members
            if registry.exercise_enabled(exercise_id, entities)
        ]
        if not usable:
            slots.append(slot)
            continue
        slots.append(replace(slot, default_exercise=usable[0]))
    return replace(template, slots=tuple(slots))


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


def _apply_deload_suggestion(prescription: Prescription, suggestion: Any) -> Prescription:
    """Record an unconfirmed scheduled deload suggestion-only (flag-off).

    Accepts a decision or a `(decision, reason)` pair; the reason is
    the composed suggestion copy naming any reactive scope already
    in force.
    """
    if suggestion is None:
        return prescription
    if isinstance(suggestion, tuple):
        decision, reason = suggestion
    else:
        decision, reason = suggestion, None
    return deload_mod.suggest(prescription, decision, reason=reason)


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
    seed: int | None = None,
    seed_source: str | None = None,
) -> Prescription:
    """Build the safe accessory-only session used when no main lift is eligible."""
    # No separate fallback length: reuse the minimum-session
    # default target (minimum-session.v1.yaml), capped by the
    # profile time-fit maximum when the options carry one. One
    # shared rule for every fallback entry point.
    target_minutes = minimum_session_mod.fallback_target_minutes(
        store.features.minimum_session,
        requested=getattr(options, "minimum_target_minutes", None),
        required_minutes=getattr(derived, "required_minutes", None),
    )
    fallback_options = replace(
        options,
        minimum_session=True,
        minimum_accessories_only=True,
        minimum_target_minutes=target_minutes,
    )
    resolved = resolver_mod.build_resolved(
        store.conn,
        for_date=for_date,
        session_type=minimum_session_mod.ACCESSORY_SESSION_TYPE,
        inputs=fallback_options,
        store=store,
        seed=seed,
        seed_source=seed_source,
    )
    signal = derived.injury_signal
    active = list(signal.active_regions)
    base = (
        templates.SessionTemplate.from_document(
            requested_session_type, session_types_body,
            collections_document=store.config.collections,
            entities=(store.taxonomy.entities if store.taxonomy is not None else None),
            patterns_document=store.config.patterns,
        )
        if session_types_body is not None
        else templates.SessionTemplate.load(requested_session_type)
    )
    main_slot = base.main_slot
    # The view's taxonomy is the one the build was given: a document build derives it from
    # `catalogue.taxonomy`, so reading the process singleton here would make the fallback's
    # omitted-pattern note depend on files the replay never read. The adapter view always
    # carries a taxonomy; the fallback keeps the guard for a view built without one.
    entities = (
        store.taxonomy.entities
        if store.taxonomy is not None
        else exercises_mod.taxonomy().entities
    )
    primary_exercise = main_slot.default_exercise if main_slot else None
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
        "target_minutes": target_minutes,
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
    minimum_include_main: bool,
    minimum_target_minutes: int | None,
    required_minutes: int,
    drop_confirmed: bool,
    projected_items: tuple[Mapping[str, Any], ...],
    projected_sessions: int,
    features,
    budget,
) -> tuple[bool, str, bool, bool, bool, int | None]:
    """Choose the build path and normalise an accessory-only request.

    Returns ``(resolver_enabled, session_type, minimum_session,
    minimum_accessories_only, minimum_include_main, minimum_target_minutes)``.
    The resolver is disabled for a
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
        request = minimum_session_mod.normalise_accessory_request(
            session_type=session_type,
            minimum_session=minimum_session,
            minimum_accessories_only=minimum_accessories_only,
            minimum_include_main=minimum_include_main,
            minimum_target_minutes=minimum_target_minutes,
            default_target_minutes=required_minutes,
        )
        session_type = request.session_type
        minimum_session = request.minimum_session
        minimum_accessories_only = request.minimum_accessories_only
        minimum_include_main = request.minimum_include_main
        minimum_target_minutes = request.minimum_target_minutes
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
        minimum_include_main, minimum_target_minutes,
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
    deload_derived,
    drop_confirmed: bool,
    top_set_intent: str | None,
    projected_items: tuple[Mapping[str, Any], ...],
    projected_sessions: int,
    config: ConfigBundle,
    features,
    budget,
    pending: list[Any],
    seed: int | None = None,
) -> Prescription:
    """Build through the resolver, falling back to an accessory-only session if needed.

    The resolver owns candidate generation, bounded search and the final evaluation. When no
    automatic main lift exists, the fixed accessory-only shape is the deliberate fallback
    rather than a failed request.
    """
    from strength_coach.prescribe import resolver
    from strength_coach.prescribe.evaluator import EvaluationInputs
    from strength_coach.prescribe.seed import SeedError, resolve_seed

    # One seed resolution per prescription (issue #113 stage 3), shared by
    # the main build and any accessory-only fallback rebuild.
    try:
        resolved_seed, seed_source = resolve_seed(
            seed, store.resolver_settings.rust_seed_override
        )
    except SeedError as exc:
        raise resolver.ResolverBuildError("dispatch", str(exc), cause=exc) from exc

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
        deload_derived=deload_derived,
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
            seed=resolved_seed,
            seed_source=seed_source,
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
                seed=resolved_seed,
                seed_source=seed_source,
            )
        raise
    return resolved.prescription

def _build_with_rust(
    store: StoreView | DocumentView,
    derived: DerivedInputs,
    *,
    for_date: str,
    session_type: str,
    document,
    thresholds,
    history,
    apply_selection: bool,
    selection_confirmed: bool,
    minimum_session: bool,
    minimum_target_minutes: int | None,
    minimum_include_main: bool,
    minimum_accessories_only: bool,
    illness_recovery: bool,
    technique_throttle: bool,
    technique_throttle_pattern: str | Sequence[str] | None,
    deload_context: deload_feature.DeloadContext,
    drop_confirmed: bool = False,
    top_set_intent: str | None = None,
    projected_items: tuple[Mapping[str, Any], ...] = (),
    projected_sessions: int = 0,
    policy_result: Any | None = None,
    rust_seed: int | None,
    config: ConfigBundle,
    features,
    budget,
    pending: list[Any],
    required_minutes: int,
    owns_pending: bool,
    injury_config=None,
    request_load_catalogue: bool = False,
) -> Prescription:
    """Build through the flagged Rust prescriber (issue #80, next step 2).

    Export -> Rust CLI -> conversion,
    then finalisation, so the result is an ordinary prescription.
    Every reducer is core-owned (issue #96): injury/per-lift/deload
    (PR A), back-flare/load-stack/trims (PR B) and technique
    throttle/minimum session/time fit (PR C, schema v9) all ran in
    the core from exported facts; the core notes/warnings are
    inserted below at the positions their Python stages occupied.
    Modifier ownership: the core owns flare/continuity and, since
    schema v7 (issue #96 PR A), the injury-ceiling/per-lift/deload
    arithmetic from exported facts; readiness is retired; taper only
    blocks top-set structure (exporter-resolved competition window).
    No Python injury/per-lift/deload reducer runs here, so nothing
    can double-apply. Any Rust failure raises
    `ResolverBuildError`: there is deliberately no fallback to the other resolver.
    When no eligible main lift exists the core rescues with an
    accessory-only session within the requested template
    (schema v15, issue #105). An explicitly requested
    accessory-only/minimum session (schema v24) is shaped
    adapter-side by the minimum-session shape logic and resolved
    by the core from the shaped slots, with the typed
    accessories-only request stated in the document. Selection
    and every load
    shape are Rust's; the reducers can only trim sets/loads, never
    change an exercise or raise a load.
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
    # Explicit accessory-only/minimum (schema v24): the same shared
    # normaliser the flag-off dispatch and direct resolver callers use —
    # selecting the accessory type, or accessories-only on a normal type,
    # is the same request.
    request = minimum_session_mod.normalise_accessory_request(
        session_type=session_type,
        minimum_session=minimum_session,
        minimum_accessories_only=minimum_accessories_only,
        minimum_include_main=minimum_include_main,
        minimum_target_minutes=minimum_target_minutes,
        default_target_minutes=required_minutes,
    )
    session_type = request.session_type
    minimum_session = request.minimum_session
    minimum_accessories_only = request.minimum_accessories_only
    minimum_include_main = request.minimum_include_main
    minimum_target_minutes = request.minimum_target_minutes
    is_accessory = session_type == minimum_session_mod.ACCESSORY_SESSION_TYPE
    if not is_accessory and session_type not in templates.SESSION_TYPES:
        raise unsupported(f"session type {session_type!r}")
    if apply_selection or selection_confirmed:
        raise unsupported("applying a stored selection")
    if projected_items or projected_sessions:
        raise unsupported("projected forecast items")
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
        deload_context=deload_context,
        technique_throttle=technique_throttle,
        technique_throttle_pattern=technique_throttle_pattern,
        minimum_session=minimum_session,
        minimum_target_minutes=minimum_target_minutes,
        minimum_include_main=minimum_include_main,
        illness_recovery=illness_recovery,
        required_minutes=required_minutes,
        history_frame=history.sets if history is not None else None,
        request_catalogue=request_load_catalogue,
    )
    output = rust_prescriber.run_rust_cli(
        settings.rust_cli_path, settings.rust_timeout_seconds, document_in
    )

    # Conversion reads slot facts from the template the document
    # was built from: the shaped accessory template for an
    # explicit accessory-only session (there is no catalogue
    # template to load for it), the configured template otherwise.
    entities = store.taxonomy.entities if store.taxonomy is not None else None
    template = (
        minimum_session_mod.build_accessory_template(
            body=config.session_types, entities=entities,
            collections_document=config.collections,
            patterns_document=config.patterns,
        )
        if is_accessory
        else templates.SessionTemplate.from_document(
            session_type, config.session_types,
            collections_document=config.collections,
            entities=(store.taxonomy.entities if store.taxonomy is not None else None),
            patterns_document=config.patterns,
        )
    )
    template_slots = {slot.id: slot for slot in template.slots}
    context = _build_rule_context(
        store, for_date=for_date, history=history, config=config, features=features
    )
    rule_document = document or load_document_text(config.rule_document)
    # Issue #153: the core owns the weekly spinal exposure flag-on
    # (selection constraint, trim and the final week fact), so the
    # Python `weekly_spinal_cap` predicate never runs in this build.
    # The adapter still consumes the other verdicts (double-
    # progression decisions for item provenance, unknown warnings,
    # the policy outcome note), so evaluate exactly those; the
    # outcome therefore no longer counts a Python spinal verdict.
    # A caller-supplied result is stripped the same way rather than
    # trusted to have excluded it.
    spinal_rule_ids = {
        rule.id for rule in rule_document.rules
        if rule.check_fn == WEEKLY_SPINAL_CAP
    }
    if policy_result is None:
        policy_result = evaluate(
            rule_document, context,
            rule_ids=[
                rule.id for rule in rule_document.rules
                if rule.id not in spinal_rule_ids
            ],
        )
    elif spinal_rule_ids:
        policy_result = policy_mod.PolicyResult(
            document_id=policy_result.document_id,
            document_version=policy_result.document_version,
            verdicts=tuple(
                verdict for verdict in policy_result.verdicts
                if verdict.rule_id not in spinal_rule_ids
            ),
        )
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
            default_exercise=exercise_id, members=(exercise_id,),
            power=bool(scheme.get("power")),
            flare=base_slot.flare if base_slot is not None else None,
            quality_stop=scheme.get("quality_stop"),
        )
        item, item_warnings = build_item_from_store(
            derived, context, slot, order_index, resolved_thresholds,
            for_date, decisions, template, exercise_id=exercise_id,
            registry=registry,
        )
        # Builder ramp is provenance only; conversion replaces it
        # with the core ramp for the core-decided load.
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
    # DUP and under-MEV are core-owned (issue #96): the exporter
    # resolved the cycle/anchor and landmark facts, the core applied
    # final schemes and the added set during selection, and the
    # notes/warnings below are the core's own outcome — no Python
    # undulation or under-MEV reducer runs in this path.
    undulation_plan = converted.undulation_note or None
    undulation_week = converted.undulation_week

    # Injury/per-lift reporting only (schema v7, issue #96 PR A): the
    # core applied the ceiling, per-lift step and deload arithmetic
    # from exported facts, and the core already scaled any
    # supplied-base load fact by the core-decided ratio. What remains
    # Python-side is the injury signal note, the blocked-volume keys
    # the trims read, the VBT target stamping and the warning/fallback
    # the core outcome carries — no reducer runs here. Loads for
    # every shape were decided in the core (schema v15).
    injury = replace(derived.injury_signal, ramp_week=context.block_week_index)
    _blocked_volume = _active_injury_volume_keys(
        injury, keys=features.volume.pattern_volume_keys,
        managed_keys=features.volume.managed_keys,
    )
    vbt_cal = rust_prescriber.vbt_result_from_output(output)
    if vbt_cal is None:
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver output has no VBT calibration",
            details={"rust_failure": "missing_vbt"},
        )
    lift_adjustment = converted.per_lift_note or {}
    _post_adjustment_rir = _primary_rir(items, _main_exercise(template))
    if converted.load_adjustment_warning:
        warnings.append(converted.load_adjustment_warning)
    if converted.load_adjustment_applied:
        fallback_level = "fatigue_reduced"

    # Back-flare, load-stack cap and trims are core-owned (schema
    # v8, issue #96 PR B): the hold/dose, the automatic stack floor
    # and the exposure/MRV/spinal trims already ran in the core from
    # exported facts, in the Python stage order, and conversion
    # stamped the final items. No Python reducer runs here; the
    # core notes/warnings are inserted at the positions their
    # Python stages occupied, preserving warning order parity.
    flare_note = converted.back_flare_note or {}
    if converted.back_flare_warning:
        warnings.append(converted.back_flare_warning)
    # Continuity is core-owned (schema v14): calibrated-else-fixed
    # factor per candidate gap, short-gap RIR, bodyweight set
    # loss, all from the exported calibration fact. Warning at
    # the Python stage's pipeline position (after back-flare,
    # before the load-stack cap); a reducing factor marks the
    # session fatigue-reduced, as the Python stage did.
    if converted.continuity_warning:
        warnings.append(converted.continuity_warning)
    if converted.continuity_reduced:
        fallback_level = "fatigue_reduced"
    if converted.load_stack_warning:
        warnings.append(converted.load_stack_warning)

    targeted_items, calibration_ids, vbt_note = _attach_vbt_targets(
        context, tuple(items), for_date, fallback_level,
        calibration=vbt_cal,
        vbt_settings=features.vbt, pending=pending, core=converted.velocity,
    )
    items = list(targeted_items)

    profile = derived.profile or {}
    exposure_note = converted.exposure_note or {"enabled": False, "applied": False}
    warnings.extend(converted.exposure_warnings)
    volume_note = converted.volume_note or {"applied": False}
    warnings.extend(converted.volume_warnings)
    spine_note = converted.spinal_note or {"applied": False}
    if converted.spinal_warning:
        warnings.append(converted.spinal_warning)
    under_mev_note = dict(converted.under_mev_note)

    # Technique throttle, minimum session and time fit are
    # core-owned (schema v9, issue #96 PR C): the request facts
    # were stamped on the exported document and the core applied
    # all three stages after the trims, in pipeline order. No
    # Python reducer runs here; the core notes/warnings are
    # inserted at the positions their Python stages occupied,
    # preserving warning order parity (deload between minimum
    # and time fit, as before).
    technique_note = converted.technique_note
    if converted.technique_warning:
        warnings.append(converted.technique_warning)
    verdict = converted.verdict
    constraint_report = constraints_mod.ConstraintReport(
        status=(
            constraints_mod.STATUS_RECORDED if verdict["athlete_state_recorded"]
            else constraints_mod.STATUS_NONE
        ),
        vetoes=tuple((veto["exercise_id"], veto["reason"]) for veto in verdict["vetoes"]),
        warnings=tuple(verdict["warnings"]),
    )
    minimum_note = converted.minimum_note
    if is_accessory:
        # Explicit accessory-only (schema v24): the note carries
        # both halves explicitly — the adapter shape provenance
        # (retained/omitted pool slots and patterns, fill sets)
        # and the core trim outcome over the winner. The core
        # `already_short` (shape already fits) is the requested
        # shape applied, not a failed minimum stage.
        core_note = dict(minimum_note or {})
        after_raw = core_note.get("after_minutes")
        after_minutes = float(after_raw) if after_raw is not None else None
        unavailable_reason = (
            str(core_note.get("reason") or "")
            if core_note.get("status") == "unavailable"
            else None
        )
        if converted.accessory_shape is None:
            raise ResolverBuildError(
                "final_integrity",
                "rust resolver output has no accessory shape",
                details={"rust_failure": "missing_accessory_shape"},
            )
        shape = minimum_session_mod.accessory_shape_from_core(
            template=template,
            slot_patterns={
                row["slot_id"]: row["pattern"]
                for row in document_in["accessory_shape"]["slot_patterns"]
            },
            outcome=converted.accessory_shape,
        )
        minimum_note = {
            **minimum_session_mod.resolver_shape_note(
                shape,
                after_minutes=after_minutes,
                unavailable_reason=unavailable_reason,
            ),
            "trimmed_sets": core_note.get("removed_sets") or 0,
            "trimmed_exercises": list(core_note.get("removed_exercises") or []),
            "emptied_slots": [
                str(row.get("slot")) for row in converted.omitted_slots
            ],
        }
        if top_set_intent in ("preferred", "required"):
            warnings.append(minimum_session_mod.ACCESSORY_TOP_SET_WARNING)
    if converted.minimum_warning:
        warnings.append(converted.minimum_warning)
    # Deload outcome from the core (schema v7): the warning is
    # inserted where the Python deload stage sat; the arithmetic
    # already happened in the core, before the trims above.
    deload_note = converted.deload_note
    if converted.deload_warning:
        warnings.append(converted.deload_warning)
    if deload_note is not None:
        fallback_level = "fatigue_reduced"
    time_fit_note = converted.time_fit_note or {}
    if converted.time_fit_warning:
        warnings.append(converted.time_fit_warning)
    warnings.extend(converted.top_set_resize_warnings)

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
    if is_accessory:
        # A synthetic accessory session has no catalogue template
        # for the weekly budget to reshape; its minimum-session
        # shape owns the volume (the flag-off derived reading).
        budget_note = {"enabled": False, "status": "derived"}
        compensation_note = {"status": "disabled", "reason": "derived session"}
    else:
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
    if converted.spinal_week is None:
        # Conversion requires the fact; this keeps a future
        # conversion change from silently re-deriving the week in
        # Python finalisation (issue #153).
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver output has no final spinal week",
            details={"rust_failure": "missing_spinal_week"},
        )
    (
        items, issues, final_warnings, session_time, spinal_cap, volume_panel,
        load_stack, stress,
    ) = _finalize_prescription(
        store, context, items, session_type, rule_document, for_date, settings,
        injury, constraint_report, policy_result, required_minutes,
        time_fit_note, budget_note, budget_config, projected_items,
        projected_sessions,
        converted.deload_evaluation_note
        if deload_context.presentation != "none" else None,
        config=config,
        load_stack_floor=resolved_thresholds.automatic_load_stack_floor,
        core_spinal_week=converted.spinal_week,
        core_accessory_capped=converted.accessory_capped,
        core_verdict=verdict,
    )
    warnings.extend(final_warnings)
    for exercise_id, reason in constraint_report.vetoes:
        veto_issue = f"CONSTRAINT_VETO:{exercise_id}:{reason}"
        if veto_issue not in issues:
            issues.append(veto_issue)

    policy = generator._policy_for_store(store)
    catalogue_digest = generator._collections_for(store).digest()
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
        "per_lift_adjustment": lift_adjustment,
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
        "continuity_calibration": converted.continuity_note or {},
        "undulation": dict(undulation_plan) if undulation_plan else {},
        "undulation_week": undulation_week,
        "recovery_guard": guard_status.as_dict(),
        "same_date_session": same_date_note,
        # The weekly volume drop is not applied flag-on (#157 B5); a profile that
        # asks for it is told so.
        "drop": (
            {"applied": False, "reason": "the weekly volume drop is not applied in Rust mode"}
            if volume_budget_mod.drop_mode_active(
                store.athlete_profile(as_of=for_date) or {}, budget
            )
            else None
        ),
        "drop_confirmed": bool(drop_confirmed),
        "selection": {"requested": False, "applied": False, "slots": []},
        "resolver": metadata,
    }
    if deload_note is not None:
        notes["deload"] = deload_note
    if converted.deload_suggestion_note is not None:
        notes["deload_suggestion"] = converted.deload_suggestion_note
    if (
        converted.deload_evaluation_note is not None
        and deload_context.presentation != "none"
    ):
        notes["deload_evaluation"] = dict(converted.deload_evaluation_note)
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
        accessory = converted.accessory_only or {}
        notes[key] = {
            "applied": True,
            "label": (
                "Injury-modified accessory session"
                if accessory and injury_omitted
                else "Modified accessory session"
                if accessory
                else "Injury-modified session"
                if injury_omitted
                else "Modified session"
            ),
            "cause": cause,
            "omitted_slots": [dict(row) for row in converted.omitted_slots],
            "omitted_required_patterns": list(converted.omitted_required_patterns),
        }
        if accessory:
            # Accessory-only rescue (schema v15): explicit in the
            # note, snapshot diagnostics and preview; the requested
            # session type stays the prescription identity.
            notes[key].update(
                {
                    "fallback": "accessory_only",
                    "requested_session_type": session_type,
                    "active_regions": list(derived.injury_signal.active_regions),
                    "target_minutes": accessory.get("target_minutes"),
                    "added_sets": accessory.get("added_sets"),
                    "capped_sets": accessory.get("capped_sets"),
                    "status": accessory.get("status"),
                }
            )
            fallback_level = "fatigue_reduced"
        omitted_names = ", ".join(
            str(row.get("slot")) for row in converted.omitted_slots
        )
        prefix = "injury-modified" if injury_omitted else "modified"
        warnings.append(f"{prefix} session: omitted {omitted_names}")
    # Suggestion-only deload warning last, as the post-build Python
    # suggest appended it.
    if converted.deload_suggestion_warning:
        warnings.append(converted.deload_suggestion_warning)

    # Exact load catalogue (issue #137): when issuance asked
    # for one, the same Rust call returned it (or a typed
    # error — best effort, the plan stands either way). A
    # malformed catalogue object is omitted with a typed
    # adapter error rather than stored or failing the plan.
    load_catalogue = None
    load_catalogue_error = None
    if request_load_catalogue:
        load_catalogue, load_catalogue_error = rust_prescriber.catalogue_from_output(output)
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
        load_catalogue=load_catalogue,
        load_catalogue_error=load_catalogue_error,
        catalogue_via_resolver=request_load_catalogue,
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
                        for item in alt_slot.members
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
                exercise_id for exercise_id in slot.members
                if registry.exercise_enabled(exercise_id, context.entities)
            ]
            if not usable:
                item_warnings.append(
                    f"{slot.id}: skipped; every collection member pattern is disabled"
                )
                continue
            if slot.default_exercise not in usable:
                # The default's pattern is disabled: the fixed path falls to
                # the first enabled collection member rather than dropping
                # the slot, and says so.
                item_warnings.append(
                    f"{slot.id}: default {slot.default_exercise} pattern disabled; "
                    f"using {usable[0]} from collection {slot.collection}"
                )
                slot = replace(slot, default_exercise=usable[0], members=tuple(usable))
            elif len(usable) != len(slot.members):
                slot = replace(slot, members=tuple(usable))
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
                (item for item in items if item.exercise_id == _main_exercise(template)),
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
    blocked_volume = _active_injury_volume_keys(
        injury, keys=resolved.volume.pattern_volume_keys,
        managed_keys=resolved.volume.managed_keys,
    )
    vbt_cal = (
        vbt if vbt is not None else _calibration_for(context, for_date, resolved.vbt)
    )
    (adjusted_items, reduction_level, reduction_warnings, reduction_factors,
     lift_adjustment) = _apply_injury_and_lift(
        derived, context, tuple(items), for_date, injury, calibration=vbt_cal,
        injury_config=injury_config,
        load_adjustment_config=resolved.thresholds.load_adjustment,
    )
    items = list(adjusted_items)
    if reduction_level == "fatigue_reduced":
        fallback_level = "fatigue_reduced"
    injury_warnings.extend(reduction_warnings)
    post_adjustment_primary_rir = _primary_rir(items, _main_exercise(template))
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
    injury_config=None,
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
        cfg = injury_config or injury_signal_mod.InjuryConfig.load()
        if cfg.flare_mild_max_level is None or cfg.flare_full_min_level is None:
            raise ValueError(
                "injuries config missing required key: flare_severity"
            )
        mild = flare_severity(
            context.symptom_level, cfg.flare_mild_max_level, cfg.flare_full_min_level
        ) == "mild"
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
        post_flare_primary_rir = _primary_rir(items, _main_exercise(template))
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
        (item for item in items if item.exercise_id == _main_exercise(template)), None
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
                # The template and collections documents travel in the bundle, so a
                # requested top set parses the policy from the document rather than from disk.
                resolver_policy.ResolverPolicy.from_text(
                    config.resolver_policy,
                    entities=(
                        store.taxonomy.entities
                        if store.taxonomy is not None else None
                    ),
                    templates_body=config.session_types,
                    collections_document=config.collections,
                    patterns_document=config.patterns,
                )
                if config is not None else resolver_policy.ResolverPolicy.load()
            )
            top_plan = top_set_mod.plan_top_set(
                primary_item,
                settings=resolver_cfg,
                eligible_lifts=policy_data.top_set.eligible_lifts,
                primary_exercise=_main_exercise(template),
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
        volume_keys=resolved.volume.pattern_volume_keys,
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
            if reasons and item.exercise_id != _main_exercise(template):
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
            tuple(items), context, document, session_type, for_date,
            session_types_body=config.session_types if config is not None else None,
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


def _core_issues(
    items: tuple[PrescriptionItem, ...],
    verdict: Mapping[str, Any],
    spinal: CoreSpinalWeek | None,
) -> list[str]:
    """Word the executability problems the core found (flag-on)."""
    by_id = {item.exercise_id: item for item in items}
    issues: list[str] = []
    for found in verdict["issues"]:
        code = found["code"]
        item = by_id[found["exercise_id"]]
        if code == "no_load":
            issues.append(f"NO_LOAD:{item.exercise_id}:{item.unknown_load_reason}")
        elif code == "load_not_positive":
            issues.append(f"LOAD_NOT_POSITIVE:{item.exercise_id}:{item.load_kg}")
        elif code == "load_not_executable":
            issues.append(
                f"LOAD_NOT_EXECUTABLE:{item.exercise_id}:{item.load_kg} "
                f"is not a multiple of {item.rounding_increment_kg}"
            )
        elif code == "erector_on_hinge_day":
            issues.append(f"ERECTOR_ON_HINGE_DAY:{item.exercise_id}")
        else:
            window = found["rir_window"]
            issues.append(
                f"RIR_OUTSIDE_WINDOW:{item.exercise_id}:{item.rir_target} "
                f"not in {window['min']}-{window['max']}"
            )
    if verdict["spinal_over_cap"]:
        if spinal is None:
            raise ValueError("a spinal-cap verdict needs the core's spinal week")
        issue = _spinal_cap_issue(spinal.week, spinal.cost, spinal.cap, dict(spinal.mix))
        if issue is not None:
            issues.append(issue)
    return issues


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
    load_stack_floor: float,
    core_spinal_week: CoreSpinalWeek | None = None,
    core_accessory_capped: tuple[str, ...] | None = None,
    core_verdict: Mapping[str, Any] | None = None,
):
    """Apply final provenance work and compute the read-only session panels.

    Structured items store the set-weighted intensity so the summary is not understated
    (DEC-RESOLVER-18); the injury signals stay advisory (DEC-INJURY-01); unrecorded athlete
    state is reported, never read as permission; and the spinal/volume panels are read-only
    projections for the UI and audit trail. Flag-on, `core_spinal_week` carries the core's
    final weekly spinal exposure (schema v27, issue #153) and both the descriptive block
    and the validation issue render from it; the Python week derivation below is the
    flag-off path only. Flag-on, `core_accessory_capped` names the exercises the core held
    at the accessory set cap (issue #155): only the warning is rendered here, and the set
    cut below is the flag-off path only.
    """
    minimum_document = config.minimum_session if config is not None else None
    minimum_cfg = (
        minimum_session_mod.MinimumSessionConfig.from_document(minimum_document)
        if minimum_document is not None
        else None
    )
    final_warnings: list[str] = []
    planned_minutes = required_minutes
    # Flag-on (`core_spinal_week` given) the core already kept the groups consistent.
    if core_spinal_week is None:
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
    # Flag-on the core has already stated the intensity, the load stack, the
    # minutes and what cannot be executed (`core_verdict`, schema v33).
    if core_verdict is None:
        items = [
            replace(item, intensity=_set_weighted_intensity(item))
            if item.set_groups else item
            for item in items
        ]
        load_stack = _load_stack(tuple(items), floor=load_stack_floor)
    else:
        load_stack = [dict(row) for row in core_verdict["load_stack"]]
    if load_stack:
        worst = load_stack[0]
        final_warnings.append(
            f"combined load reduction {worst['reduction_pct']:.1f}% on "
            f"{worst['exercise_id']} ({', '.join(worst['components'])}); "
            f"the {(1.0 - load_stack_floor) * 100:.0f}% cap covers the per-lift "
            "adjustment+continuity only, not e1RM decay or deload"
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
        if core_accessory_capped:
            final_warnings.append(
                "MOD-MIN-001: accessory set cap held "
                f"{', '.join(core_accessory_capped)} at {cap_cfg.accessory_max_sets} "
                "set(s) before any reduction"
            )
        for item in items if core_accessory_capped is None else ():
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

    if core_verdict is None:
        issues = validate_prescription(
            tuple(items), context, document, session_type, for_date,
            session_types_body=config.session_types if config is not None else None,
            core_spinal_week=core_spinal_week,
        )
    else:
        issues = _core_issues(tuple(items), core_verdict, core_spinal_week)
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
    estimated_minutes = (
        minimum_session_mod.estimate_minutes(tuple(items), config=minimum_cfg)
        if core_verdict is None else core_verdict["session_minutes"]
    )
    session_time = {
        "planned_minutes": planned_minutes,
        "estimated_minutes": estimated_minutes,
        "over_planned": estimated_minutes > planned_minutes,
        "configured_max_minutes": required_minutes,
        "time_fit_status": time_fit_note["status"],
    }

    if core_spinal_week is not None:
        spinal_cap = _spinal_cap_block(
            core_spinal_week.week, core_spinal_week.cost, core_spinal_week.cap
        )
    else:
        spine_rule = document.rule("PRG-SPINE-001")
        span_week, spine_cost, spine_cap, _spine_mix = _week_spinal(
            spine_rule, context, tuple(items), for_date
        )
        spinal_cap = _spinal_cap_block(span_week, spine_cost, spine_cap)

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
    from strength_coach import settings_profile

    return volume_budget_mod.BudgetConfig.from_document(
        config.volume,
        config.volume_indirect,
        profile_budget=settings_profile.budget_overrides(conn, for_date),
        profile_top_up=settings_profile.top_up_overrides(conn, for_date),
        patterns_document=config.patterns,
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
    illness_recovery: bool = False,
    technique_throttle: bool = False,
    technique_throttle_pattern: str | Sequence[str] | None = None,
    deload_context: deload_feature.DeloadContext | None = None,
    _deload_derived: Any | None = None,
    drop_confirmed: bool = False,
    top_set_intent: str | None = None,
    use_resolver: bool | None = None,
    apply_drop: bool = True,
    projected_items: tuple[Mapping[str, Any], ...] = (),
    projected_sessions: int = 0,
    policy_result: Any | None = None,
    rust_seed: int | None = None,
    request_load_catalogue: bool = False,
) -> Prescription:
    """Generate the session for `for_date`.

    With `rust_resolver.enabled` on (and no explicit template /
    `use_resolver=False` internal build), generation runs the flagged
    Rust prescriber instead of the Python resolver and a Rust failure
    fails the build with no Python fallback (issue #80). Both resolver
    paths share one session-seed model (issue #113 stage 3). Seed
    precedence: the UI seed override wins; otherwise a rebuild of the
    same date/type reuses the latest stored snapshot seed (looked up
    here, so web prescribe, CLI `--force`, the iOS plan worker and
    pre-generation all regenerate on the same draw); otherwise entropy
    is drawn per fresh prescribe and stored in the snapshot. An explicit
    `rust_seed` (the historical parameter name) overrides the stored
    lookup (tests/replay/benchmarks).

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
        # Regeneration seed reuse (issues #88/#113): every production entry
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
    with queries.clean_sets_snapshot(conn):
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
            illness_recovery=illness_recovery,
            technique_throttle=technique_throttle,
            technique_throttle_pattern=technique_throttle_pattern,
            deload_context=deload_context or deload_feature.NO_DELOAD,
            drop_confirmed=drop_confirmed,
            top_set_intent=top_set_intent,
            use_resolver=use_resolver,
            apply_drop=apply_drop,
            projected_items=projected_items,
            projected_sessions=projected_sessions,
            rust_seed=rust_seed,
            request_load_catalogue=request_load_catalogue,
        )
        prescription = build_from_inputs(
            inputs, store=store, pending=pending, policy_result=policy_result,
            _deload_derived=_deload_derived,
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
    thresholds = store.features.thresholds
    return gather.history_inputs(
        store.conn,
        e1rm_rep_caps=(
            thresholds.e1rm_max_reliable_reps,
            thresholds.e1rm_max_usable_reps,
        ),
    )


_PRESCRIPTION_CACHE_VERSION = "prescription-result-v2"
_PRESCRIPTION_CACHE_MAX = 8
_PRESCRIPTION_CACHE: OrderedDict[
    tuple[str, str, str, str], tuple[Prescription, tuple[Any, ...]]
] = OrderedDict()
_PRESCRIPTION_CACHE_LOCK = threading.Lock()


def clear_prescription_cache() -> None:
    """Forget every built prescription held by this process's result cache.

    The cache is in-process only. Tests and benchmarks clear it so a repeated request is
    measured from the engine rather than as a hit.
    """
    with _PRESCRIPTION_CACHE_LOCK:
        _PRESCRIPTION_CACHE.clear()


def _prescription_cache_key(
    inputs: PrescriptionInputs, deload_digest: str = "",
) -> tuple[str, str, str, str]:
    """The content key for one built prescription.

    Scheme and code version plus the document digest; a deload-bearing build
    also carries the digest of the schedule/symptom state the document does
    not hold (issue #125).
    """
    return (
        _PRESCRIPTION_CACHE_VERSION,
        __version__,
        inputs.digest(),
        deload_digest,
    )


def _cached_prescription(
    key: tuple[str, str, str, str],
) -> tuple[Prescription, tuple[Any, ...]] | None:
    """Return a cached build and move it to the most-recently-used end."""
    with _PRESCRIPTION_CACHE_LOCK:
        entry = _PRESCRIPTION_CACHE.get(key)
        if entry is not None:
            _PRESCRIPTION_CACHE.move_to_end(key)
        return entry


def _cache_prescription(
    key: tuple[str, str, str, str], entry: tuple[Prescription, tuple[Any, ...]],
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
    _deload_derived: Any | None = None,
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
    `use_cache=False` for a fresh evaluation or a timing measurement. A build with a deload
    presentation also carries a digest of the schedule ledgers and symptom rows, which the
    document does not hold; a caller-supplied derived deload outcome is folded in as well.

    This is an internal seam, not a published contract: see `prescribe/inputs.py`.
    """
    if inputs.derived is None:
        raise ValueError(
            "build_from_inputs requires the derived block; gather it with "
            "gather.derived_inputs so the build reads no dated state of its own"
        )
    sink = [] if pending is None else pending
    before = len(sink)
    # An entropy-seeded resolver build (either path, issue #113 stage 3)
    # must not be memoised: a repeat request with identical inputs is a
    # fresh prescribe and draws a fresh seed. A stored/override seed is
    # part of the input document, so those builds cache (and reproduce)
    # normally. The fixed-template path draws no seed and caches as before.
    # A deload presentation also derives from schedule-ledger and symptom
    # state the input document does not carry (issue #125). That raw state is
    # folded into the cache key below when a database connection is present;
    # a caller-supplied derived outcome is itself part of the key.
    deload_presentation = getattr(inputs.deload_context, "presentation", "none")
    if deload_presentation != "none" and _deload_derived is None \
            and getattr(store, "conn", None) is None:
        use_cache = False
    if use_cache and inputs.rust_seed is None and inputs.template is None \
            and inputs.use_resolver is not False:
        settings = getattr(store, "resolver_settings", None)
        if settings is not None and (settings.rust_enabled or settings.enabled) \
                and settings.rust_seed_override < 0:
            use_cache = False
    cache_key = None
    if use_cache:
        try:
            conn = getattr(store, "conn", None)
            parts: list[str] = []
            if _deload_derived is not None:
                derived = canonical_json(_deload_derived, path="deload_derived")
                parts.append(
                    "derived:"
                    + hashlib.sha256(derived.encode("utf-8")).hexdigest()
                )
            if deload_presentation != "none" and conn is not None:
                parts.append(
                    "state:" + deload_feature.cache_digest(conn, inputs.for_date)
                )
            deload_digest = "|".join(parts)
            cache_key = _prescription_cache_key(inputs, deload_digest)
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
    with exercise_collections.parse_cache_scope():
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
            illness_recovery=inputs.illness_recovery,
            technique_throttle=inputs.technique_throttle,
            technique_throttle_pattern=inputs.technique_throttle_pattern,
            deload_context=inputs.deload_context or deload_feature.NO_DELOAD,
            _deload_derived=_deload_derived,
            drop_confirmed=inputs.drop_confirmed,
            top_set_intent=inputs.top_set_intent,
            use_resolver=inputs.use_resolver,
            apply_drop=inputs.apply_drop,
            projected_items=inputs.projected_items,
            projected_sessions=inputs.projected_sessions,
            policy_result=policy_result,
            rust_seed=inputs.rust_seed,
            request_load_catalogue=inputs.request_load_catalogue,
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
    with exercise_collections.parse_cache_scope():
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
        rep_ranges=templates.all_rep_ranges(
            body=config.session_types,
            collections_document=config.collections,
            entities=(store.taxonomy.entities if store.taxonomy is not None else None),
            patterns_document=config.patterns,
        ),
        history=history,
        spinal_cap=features.spinal_cap,
        spinal_costs=features.spinal_costs,
        spinal_set_factors=features.spinal_set_factors,
        spinal_intensity_factors=features.spinal_intensity_factors,
        entities=store.taxonomy.entities if store.taxonomy is not None else None,
        decay=features.decay,
        e1rm_rep_caps=(
            features.thresholds.e1rm_max_reliable_reps,
            features.thresholds.e1rm_max_usable_reps,
        ),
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
    illness_recovery: bool = False,
    technique_throttle: bool = False,
    technique_throttle_pattern: str | Sequence[str] | None = None,
    deload_context: deload_feature.DeloadContext | None = None,
    _deload_derived: Any | None = None,
    drop_confirmed: bool = False,
    top_set_intent: str | None = None,
    use_resolver: bool | None = None,
    apply_drop: bool = True,
    projected_items: tuple[Mapping[str, Any], ...] = (),
    projected_sessions: int = 0,
    policy_result: Any | None = None,
    rust_seed: int | None = None,
    request_load_catalogue: bool = False,
) -> Prescription:
    """Build the prescription from a resolved view. The shared body of both entry points."""
    config = store.config
    features = store.features
    # Region/link table from the bundle document; ceiling values and
    # excluded regions come from the resolved profile, so those
    # overrides move the flag-off load guard. The structural injury
    # policy (flare boundary, back-flare region) is Rust-core-only;
    # flag-off keeps the YAML boundary and low_back semantics
    # (issue #98 PR 2). A bundle without the injuries document (old
    # saved inputs) falls back to the file the load guard itself
    # would have read, still with the profile ceilings applied.
    injury_config = features.injury_config(
        injury_signal_mod.InjuryConfig.from_document(
            config.injuries, taxonomy=store.taxonomy
        )
        if config.injuries is not None
        else injury_signal_mod.InjuryConfig.load()
    )
    budget = store.budget
    pending = [] if pending is None else pending
    required_minutes = derived.required_minutes
    deload_context = deload_context or deload_feature.NO_DELOAD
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
            apply_selection=apply_selection,
            selection_confirmed=selection_confirmed,
            minimum_session=minimum_session,
            minimum_target_minutes=minimum_target_minutes,
            minimum_include_main=minimum_include_main,
            minimum_accessories_only=minimum_accessories_only,
            illness_recovery=illness_recovery,
            technique_throttle=technique_throttle,
            technique_throttle_pattern=technique_throttle_pattern,
            deload_context=deload_context,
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
            request_load_catalogue=request_load_catalogue,
        )
    if illness_recovery:
        # MOD-ILL-001, flag-off: the fixed-template minimum shape without a top set.
        # Flag-on the core derives this from the stated choice.
        minimum_session = True
        minimum_include_main = False
        top_set_intent = "off"
    (
        resolver_enabled, session_type, minimum_session, minimum_accessories_only,
        minimum_include_main, minimum_target_minutes,
    ) = _resolve_build_mode(
        store,
        for_date=for_date,
        session_type=session_type,
        template=template,
        use_resolver=use_resolver,
        minimum_session=minimum_session,
        minimum_accessories_only=minimum_accessories_only,
        minimum_include_main=minimum_include_main,
        minimum_target_minutes=minimum_target_minutes,
        required_minutes=required_minutes,
        drop_confirmed=drop_confirmed,
        projected_items=projected_items,
        projected_sessions=projected_sessions,
        features=features,
        budget=budget,
    )
    # Flag-off deload derivation, once per build (issue #125): the
    # Python restatement of the core derivation for this
    # presentation, from the same resolved policy. Candidate
    # evaluations share the derived outcome through
    # `_deload_derived` instead of re-deriving per candidate.
    if _deload_derived is None:
        if deload_context.presentation == "none":
            _deload_derived = (None, None, {"status": "not_evaluated"})
        elif getattr(store, "conn", None) is None:
            raise ValueError(
                "a deload presentation needs a database connection; "
                "document builds derive no deload state"
            )
        else:
            _deload_derived = deload_feature.compose_build_decision(
                store.conn,
                for_date,
                deload_context,
                config=features.deload,
                injury_config=injury_config,
                history=history,
            )
    assert _deload_derived is not None
    deload_decision, deload_suggestion_event, deload_diagnostics = _deload_derived
    if deload_context.presentation == "none":
        deload_diagnostics = None
    deload_suggestion = None
    if deload_suggestion_event is not None:
        reactive_in_force = (
            deload_decision
            if deload_decision is not None
            and deload_decision.trigger in ("reactive", "reactive_local")
            else None
        )
        deload_suggestion = (
            deload_suggestion_event,
            deload_feature.suggestion_copy(
                deload_suggestion_event, reactive_in_force,
                config=features.deload,
            ),
        )
    if resolver_enabled:
        return _apply_deload_suggestion(_build_with_resolver(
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
            deload_derived=_deload_derived,
            drop_confirmed=drop_confirmed,
            top_set_intent=top_set_intent,
            projected_items=projected_items,
            projected_sessions=projected_sessions,
            config=config,
            features=features,
            budget=budget,
            pending=pending,
            seed=rust_seed,
        ), deload_suggestion)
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
            collections_document=config.collections,
            entities=(store.taxonomy.entities if store.taxonomy is not None else None),
            patterns_document=config.patterns,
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

    registry = pattern_registry.registry_from_config(
        getattr(config, "patterns", None), entities=context.entities
    )
    template = _normalise_slot_defaults(template, registry, context.entities)
    items, item_warnings = _build_items_from_template(
        derived, context, template, thresholds, for_date, decisions,
        selection_rows, selection_notes, selection_confirmed,
        registry=registry,
    )
    warnings.extend(item_warnings)
    items, dup_plan, undulation_warnings = _apply_undulation_week(
        derived, context, items, template, thresholds, for_date, decisions, undulation,
        resolved, config=config,
    )
    warnings.extend(undulation_warnings)
    base_primary_rir = _primary_rir(items, _main_exercise(template))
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
        injury_config=injury_config,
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
        load_stack_floor=thresholds.automatic_load_stack_floor,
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
    return _apply_deload_suggestion(prescription, deload_suggestion)


def _constraint_report(
    derived: DerivedInputs, exercise_ids: list[str], *, entities=None
) -> Any:
    """The constraint report from the document's stored rules and ratings."""
    return constraints_mod.evaluate_from_records(
        derived.constraints, derived.constraints_ratings, exercise_ids, entities=entities,
    )


def _reset_weeks(breaks: Sequence[Mapping[str, Any]], for_date: str,
                 weeks: int) -> tuple[int, ...]:
    """ISO weeks to reset the under-MEV clock (shared with the Rust exporter, #96)."""
    return volume_feature.reset_weeks(breaks, for_date, weeks)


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

    Accessory items are preferred; main lifts are eligible only when the shared
    top-up policy allows main lifts and no accessory exists for the group. The MRV cap
    runs afterwards and can still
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
        str(
            row.get("group")
            or volume_feature.volume_target_key(
                row["pattern"], keys=cfg.pattern_volume_keys
            )
        )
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
            if (not item.essential or cfg.top_up_allow_main)
            and item.exercise_id
            and item.exercise_id not in skip
            and volume_feature.volume_target_key(
                context.entity(item.exercise_id).get("pattern") or "",
                keys=cfg.pattern_volume_keys,
            ) == key
        ]
        if not indexes:
            continue
        if blocked_volume and key in blocked_volume:
            blocked_injury.append({"key": key, "region": blocked_volume[key]})
            continue
        indexes.sort(key=lambda i: (bool(out[i].essential), i))
        index = indexes[0]
        item = out[index]
        add = cfg.under_mev_add_sets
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
            key = (
                volume_feature.volume_target_key(pattern, keys=cfg.pattern_volume_keys)
                if pattern else None
            )
            if key:
                count = int((prior["exercise_id"].astype(str) == exercise_id).sum())
                prior_counts[key] = prior_counts.get(key, 0) + count

    proposed: dict[str, list[int]] = {}
    for index, item in enumerate(items):
        pattern = context.entity(item.exercise_id).get("pattern")
        key = (
            volume_feature.volume_target_key(pattern, keys=cfg.pattern_volume_keys)
            if pattern else None
        )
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
              else registry.spinal_params(rule)["cap"]),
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

    spinal = registry.spinal_params(rule)
    excluded = {str(p) for p in spinal["excluded_patterns"]}
    costs = dict(spinal["costs"])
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
    keys=None,
    *,
    managed_keys,
) -> dict[str, str]:
    """Volume keys blocked for added sets (DEC-INJURY-12).

    See `volume_budget.active_injury_volume_keys` for the rule. The managed
    key list is the YAML structural policy carried on the resolved volume
    config (issue #98 PR 4); the flag-on core derives the same map from the
    exported policy and raw safety facts.
    """
    return volume_budget_mod.active_injury_volume_keys(
        signal, keys=keys, managed_keys=managed_keys
    )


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
    load_adjustment_config=None,
) -> tuple[tuple[PrescriptionItem, ...], str, tuple[str, ...], dict[str, float],
           dict[str, lift_adjustment_feature.LiftAdjustment]]:
    """Apply the injury ceiling and the per-lift adjustment.

    The ceiling is the only remaining load cap. The removed readiness factor, the sleep/energy
    floor and the set valve are gone; the per-lift prior can take one step down.
    """
    # YAML-authoritative policy (issue #96 PR A): bands/weights/threshold
    # come from thresholds.v1.yaml via the resolved feature settings;
    # the flag-on Rust core receives the same numbers in its document.
    from strength_coach.domain.load_adjustment import LoadAdjustmentConfig

    adjustment_cfg = load_adjustment_config or LoadAdjustmentConfig.load()
    lift_scores = lift_adjustment_feature.compute(
        context.sets,
        [item.exercise_id for item in items],
        for_date,
        calibration=calibration,
        entities=context.entities,
        config=adjustment_cfg,
    )
    prepared: dict[str, tuple[float, float, int, float]] = {}
    for item in items:
        entity = (context.entities or {}).get(item.exercise_id, {})
        ceiling = load_guard.injury_ceiling_from_signal(
            item.exercise_id, entity, signal=injury, config=injury_config,
        )
        score = min(1.0, ceiling)
        factor, rir_bump = load_guard.factor_for(score, adjustment_cfg)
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
            factor, rir_bump = load_guard.step_down(factor, rir_bump, adjustment_cfg)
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
            else min(adjustment_cfg.rir_cap, item.rir_target + rir_bump)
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


def _load_stack(
    items: tuple[PrescriptionItem, ...], *, floor: float,
) -> list[dict]:
    """Items at/below the YAML automatic load-stack floor, with components.

    The floor is thresholds YAML (`automatic_load_stack_floor`), the
    same value the cap enforces on both paths; no reporting literal.
    """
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
        if item.load_kg in (None, 0) or item.load_factor > floor + 1e-9:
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
    below this floor. This prevents the automatic stack from silently exceeding the guard.
    Flag-off only: the Rust core owns this cap on the flag-on path
    (issue #96 PR B) from the same YAML floor.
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
            if prior * multiplier < thresholds.automatic_load_stack_floor:
                # The per-lift adjustment is already on the item; do not let the pair exceed the
                # YAML load-stack floor. If the adjustment alone is beyond it, add nothing further.
                applied = min(1.0, thresholds.automatic_load_stack_floor / prior)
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
            if prior * multiplier < thresholds.automatic_load_stack_floor:
                applied = min(1.0, thresholds.automatic_load_stack_floor / prior)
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


@dataclass(frozen=True)
class _VbtChoice:
    """Targets one item carries: the leading one first, each with the values to print."""

    picks: tuple[tuple[Any, float, float | None, float | None, str], ...] = ()
    unavailable: tuple[dict[str, Any], ...] = ()
    withheld: bool = False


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


def _rep_entry(
    target, value, low, high, basis: str, for_date: str, ids: list[str],
    *, policy: Mapping[str, Any] | None, pending: list[Any],
) -> dict[str, Any]:
    """Freeze one per-rep target with its provenance and calibration id."""
    pending.append(target)
    calibration_id = calibration_id_for(target, for_date)
    ids.append(calibration_id)
    return VbtTarget(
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
        policy=dict(policy or {}),
    ).as_dict()


def _choose_vbt(result, item, unreliable: Sequence[str]) -> _VbtChoice:
    """Flag-off choice of targets. Flag-on the core states it (`_core_vbt_choice`)."""
    if item.exercise_id in unreliable:
        return _VbtChoice(withheld=True)
    target = _lowest_resolved_target(result, item)
    if target is None:
        return _VbtChoice()
    primary = (target, *_target_values(target, item))
    low, high = int(item.reps_low), int(item.reps_high)
    if high <= low or _pooled_covers(target, item):
        return _VbtChoice(picks=(primary,))
    reasons = getattr(result, "notes", None) or {}
    picks = [primary]
    unavailable = []
    for reps in range(low, high + 1):
        found = result.lookup(item.exercise_id, reps)
        if found is None:
            note = reasons.get((str(item.exercise_id), reps))
            if note:
                unavailable.append({"rep_count": reps, **note})
        elif reps != int(target.rep_count):
            picks.append((found, *_target_values(found, item)))
    return _VbtChoice(picks=tuple(picks), unavailable=tuple(unavailable))


def _core_vbt_choice(result, item, stated: Mapping[str, Any] | None) -> _VbtChoice:
    """The core's choice, joined to the calibration objects that carry provenance."""
    if not stated:
        return _VbtChoice()
    if stated.get("withheld"):
        return _VbtChoice(withheld=True)
    frames = {
        "recent": getattr(result, "recent", None),
        "full": getattr(result, "full", result),
    }
    picks = tuple(
        (
            next(
                target for target in frames[pick["frame"]].targets
                if target.exercise_id == item.exercise_id
                and target.rep_count == pick["rep_count"]
                and target.scope == pick["scope"]
                and target.is_available
            ),
            pick["target_mps"], pick["low_mps"], pick["high_mps"], pick["basis"],
        )
        for pick in stated.get("targets") or []
    )
    reasons = getattr(result, "notes", None) or {}
    unavailable = tuple(
        {"rep_count": int(reps), **reasons[(str(item.exercise_id), int(reps))]}
        for reps in stated.get("unavailable_reps") or []
    )
    return _VbtChoice(picks=picks, unavailable=unavailable)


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
    core: Mapping[str, Mapping[str, Any]] | None = None,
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

    ``core`` is the Rust core's stated choice per exercise; without it (flag-off) the choice
    is made here.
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
        choice = (
            _choose_vbt(result, item, settings.unreliable_exercises) if core is None
            else _core_vbt_choice(result, item, core.get(item.exercise_id))
        )
        if choice.withheld:
            withheld.append(item.exercise_id)
        if not choice.picks:
            out.append(item)
            continue
        target, value, low, high, basis = choice.picks[0]
        pending.append(target)
        calibration_id = calibration_id_for(target, for_date)
        ids.append(calibration_id)
        per_rep = tuple(
            _rep_entry(*pick, for_date, ids, policy=policy, pending=pending)
            for pick in choice.picks[1:]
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
                    unavailable=choice.unavailable,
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
        exercise for slot in template.slots if slot.power for exercise in slot.members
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
            name = undulation.fallback_for(item.essential)
        scheme = schemes.get(name)
        pattern = context.entity(item.exercise_id).get("pattern")
        if (
            name == schemes.maximal_hinge_scheme
            and item.essential
            and str(pattern) in schemes.maximal_hinge_warning_patterns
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
            default_exercise=item.exercise_id, members=(item.exercise_id,),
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
                item.exercise_id, context.entities, config.pattern_volume_keys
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
        volume_budget_mod.pattern_sets(
            rows, ledger_keys=config.ledger_keys,
            entities=context.entities, keys=config.pattern_volume_keys,
        ),
        [entry["sets"] for entry in data["future"]],
        ledger_keys=config.ledger_keys,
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
        default_exercise=exercise_id, members=(exercise_id,),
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
    return flare_mod.resolve_flare_policy(
        slot_flare=slot.flare,
        essential=bool(slot.essential),
        entity=entity,
        power_exercise=power_exercise,
        symptom_flare=context.symptom_flare,
    )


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
                                  robust_window_days=thresholds.e1rm_robust_window_days,
                                  continuity_medium_days=thresholds.continuity_medium_days)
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

    `registry` is the gathered pattern registry (power_patterns +
    quality-stop wording from `config/patterns.v1.yaml`); callers that
    already hold the build's config snapshot pass it so a snapshot
    replay reads its own document. Without one, the shipped YAML is
    loaded — code compiles in no pattern set or wording either way.
    """
    warnings: list[str] = []
    if exercise_id is None:
        exercise_id, chosen_variant = _choose_exercise(slot, context)
        if chosen_variant:
            warnings.append(f"{slot.id}: chose {exercise_id} from collection {slot.collection} {list(slot.members)}")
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
    plan: Mapping[str, Any],
    groups: Sequence[Mapping[str, Any]],
) -> tuple[PrescriptionItem, tuple[str, ...], dict[str, Any]]:
    """Flag-on substitution/addition through the Rust core (issue #88 B).

    The core load-solves the one forced exercise (back-flare
    hold/dose, load-stack cap and continuity included, exactly as
    generation — schema v10, issue #96 PRs B+C, session fit
    neutralised); failure raises
    `ResolverBuildError` with no Python fallback and no Python
    reducer runs afterwards. VBT attaches from the core calibration
    so a substituted lift
    with a trustworthy calibration keeps its target and a stale one
    is never carried across.
    """
    from strength_coach.prescribe import rust_prescriber
    from strength_coach.prescribe.resolver import ResolverBuildError

    store = StoreView.from_connection(conn, for_date)
    entity = props
    if store.taxonomy is not None:
        entity = store.taxonomy.entities.get(exercise_id, props)
    item, warnings, vbt_result, velocity = rust_prescriber.resolve_forced_exercise(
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
        deload_decision=rust_prescriber.plan_deload_decision(plan),
        group_shape=groups,
    )
    pending: list[Any] = []
    if vbt_result is None:
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver output has no VBT calibration",
            details={"rust_failure": "missing_vbt"},
        )
    items, _, vbt_note = _attach_vbt_targets(
        context, (item,), for_date, "full",
        calibration=vbt_result,
        vbt_settings=resolved.vbt,
        pending=pending,
        core=velocity,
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
    plan: Mapping[str, Any],
    groups: Sequence[Mapping[str, Any]] = (),
) -> tuple[PrescriptionItem, tuple[str, ...], dict[str, Any]]:
    """Re-solve one swapped exercise through the normal prescription solver.

    The replacement keeps the slot's sets/reps/RIR shape but gets its own load, warm-up ramps
    and VBT target from its own history and calibration. It is deliberately not the old lift's
    load: the only thing carried across is the plan identity and the substitution provenance.

    With `rust_resolver.enabled` on, the forced exercise is load-solved
    by the Rust core instead (issue #88 part B) and any failure raises
    `ResolverBuildError` — no Python fallback. The core also applies the
    load reduction of the deload `plan` was issued under. Flag off, the Python
    solver below is byte-identical to before.
    """
    resolved = settings_profile.feature_settings(conn, for_date)
    if session_type == minimum_session_mod.ACCESSORY_SESSION_TYPE:
        # The synthetic accessory session has no catalogue template; its
        # cross-template pool supplies the rep ranges and fixed-path facts.
        view = StoreView.from_connection(conn, for_date)
        template = minimum_session_mod.build_accessory_template(
            body=view.config.session_types,
            entities=(view.taxonomy.entities if view.taxonomy is not None else None),
            collections_document=view.config.collections,
            patterns_document=view.config.patterns,
        )
    else:
        template = templates.SessionTemplate.load(session_type)
    context = RuleContext.from_store(
        conn,
        end=for_date,
        rep_ranges=template.rep_ranges(),
        decay=resolved.decay,
        e1rm_rep_caps=(
            resolved.thresholds.e1rm_max_reliable_reps,
            resolved.thresholds.e1rm_max_usable_reps,
        ),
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
            plan=plan,
            groups=groups,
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
        default_exercise=exercise_id, members=(exercise_id,),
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


def replacement_set_groups(
    conn,
    *,
    for_date: str,
    solved: PrescriptionItem,
    groups: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """The set groups of a swapped item that had them.

    Flag-on they are the core's, from `resolve_replacement(groups=...)`. Flag-off the
    slot's shape is re-solved here, as before.
    """
    from strength_coach.prescribe import catalogue as catalogue_mod
    from strength_coach.prescribe.resolver_settings import ResolverSettings

    if ResolverSettings.load(conn, for_date).rust_enabled:
        return [group_payload(group, index) for index, group in enumerate(solved.set_groups)]
    return catalogue_mod.shape_from_base(
        [dict(group) for group in groups],
        e1rm_kg=solved.e1rm_kg,
        load_kg=solved.load_kg,
        increment_kg=float(solved.rounding_increment_kg or 0),
    )


def _choose_exercise(slot: templates.Slot, context: RuleContext) -> tuple[str, bool]:
    """The fixed-template choice: the slot default.

    Collection membership is resolver permission; it does not make the
    fixed path rotate to the most recently trained member. Without a
    default the first member is used and flagged as a collection choice.
    """
    if slot.default_exercise:
        return slot.default_exercise, False
    if not slot.members:
        raise ValueError(f"slot {slot.id!r} has no default exercise or collection members")
    return slot.members[0], True


def _e1rm_decay(
    context: RuleContext, age_days: float, *, continuity_medium_days: int
) -> float:
    """Age decay, unless the continuity modifier already handles a long gap.

    A gap reaching the continuity medium band (thresholds YAML
    `continuity.medium_gap_days`, issue #98 PR 3) triggers MOD-GAP-001's
    load reduction; decaying the e1RM as well would double-count the
    same absence. A stale lift while training continues (small gap)
    still decays normally.
    """
    if context.gap_days is not None and context.gap_days >= continuity_medium_days:
        return 1.0
    return e1rm_decay_feature.factor(age_days, getattr(context, "decay", None))


def _latest_load_base(
    derived: DerivedInputs, context: RuleContext, exercise_id: str, for_date: str,
    window_days: int,
    *,
    source: str = config_mod.E1RM_BEST_USABLE,
    robust_window_days: int = 28,
    continuity_medium_days: int,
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
        decay_factor=lambda age: _e1rm_decay(
            context, age, continuity_medium_days=continuity_medium_days
        ),
        history_equivalents=exercises_mod.history_equivalents(
            exercise_id, entities=context.entities
        ),
    )


def _latest_e1rm(
    conn, context: RuleContext, exercise_id: str, for_date: str, window_days: int,
    *,
    source: str = config_mod.E1RM_BEST_USABLE,
    robust_window_days: int = 28,
    continuity_medium_days: int,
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
        continuity_medium_days=continuity_medium_days,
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
        float(value) * _e1rm_decay(
            context, int(age),
            continuity_medium_days=thresholds.continuity_medium_days,
        )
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
    *,
    session_types_body: str | None = None,
    core_spinal_week: CoreSpinalWeek | None = None,
) -> list[str]:
    """V0-SCOPE §4.4: a prescription must be executable before it is shown.

    Flag-on, the spinal issue renders from the core's final week
    fact (schema v27, issue #153); without it the Python week
    derivation judges (flag-off builds and the offline audit in
    `validity.validate_prescription_output`, an independent checker
    that must not trust the build's own facts)."""
    issues: list[str] = []
    hinge_day = templates.hinge_day_for(session_type, session_types_body)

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
            and hinge_day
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

    if core_spinal_week is not None:
        issue = _spinal_cap_issue(
            core_spinal_week.week, core_spinal_week.cost,
            core_spinal_week.cap, dict(core_spinal_week.mix),
        )
    else:
        rule = document.rule("PRG-SPINE-001")
        week, cost, cap, mix = _week_spinal(rule, context, items, for_date)
        issue = _spinal_cap_issue(week, cost, cap, mix)
    if issue is not None:
        issues.append(issue)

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
    volume_keys=None,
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
            str(context.entity(exercise_id).get("pattern") or ""), keys=volume_keys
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

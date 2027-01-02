"""Resolver candidate pools and the reference generator (Step 2).

This module chooses exercises for the four canonical session types. It does not build a
prescription, persist a session, choose a top set or apply the volume budget; those are later
steps. When the resolver flag is off, the fixed blueprint remains in use.

Candidate ordering is algorithm-owned and seeded (issue #113 stage 3): the same policy,
settings, athlete state, history and session seed produce the same pools and result. The
seed is resolved once per prescription (override, stored snapshot, or fresh entropy) and
stored in the snapshot; direct diagnostic callers pin it. No LLM and no global RNG
participate.
"""

from __future__ import annotations

import datetime as dt
import json
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import dataclass, field, replace
from typing import Any

import pandas as pd

from strength_coach import settings_profile
from strength_coach.domain.athlete_state import suitability_values
from strength_coach.features import dwell as dwell_feature
from strength_coach.features import (
    injury_signal,
    recent_stress,
    volume,
)
from strength_coach.prescribe import resolver_policy, templates
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.prescribe.seed import PINNED_SEED
from strength_coach.prescribe.store_view import DocumentView, StoreView
from strength_coach.rules import RuleContext
from strength_coach.rules import loader as rules_loader
from strength_coach.rules import registry as rules_registry
from strength_coach.utils import exercises, pattern_registry

# A lift with no entry inside the recent-stress window has had no recent hard work, so it
# scores the best fatigue value rather than a neutral-worse 0.5: scoring "unknown" below a
# small real exposure let a recently trained lift outrank an idle one (DEC-RESOLVER-10 note).
STRESS_MISSING = 1.0
COVERAGE_FACTORS = {"balanced": 0.15, "under_target": 0.25, "strict": 0.35}

# The reference generator is a test/diagnostic path; its former settings
# profile knobs are retired. These frozen values preserve its default score
# arithmetic without exposing dead configuration.
REFERENCE_WEIGHTS = {"fatigue": 0.1, "spinal": 0.15, "injury": 0.15, "dwell": 0.1}
REFERENCE_COVERAGE_PRIORITY = "balanced"
REFERENCE_UNDER_TARGET_WEIGHT = 1.0
REFERENCE_OVER_TARGET_WEIGHT = 1.0


class GenerationError(ValueError):
    """The generator cannot produce a valid session for a slot."""

    code = "pool_generation"

    def __init__(
        self,
        message: str,
        *,
        session_type: str | None = None,
        slot_id: str | None = None,
    ) -> None:
        self.session_type = session_type
        self.slot_id = slot_id
        super().__init__(message)


@dataclass(frozen=True)
class GeneratedSlot:
    """Generated exercise choice and prescription data for one template slot."""

    slot_id: str
    exercise_id: str
    pattern: str | None
    score: float
    reasons: tuple[str, ...]
    alternatives: tuple[str, ...]
    pending_rating: bool


@dataclass(frozen=True)
class GeneratedSession:
    """Complete generated session with its selected slots and diagnostics."""

    for_date: str
    session_type: str
    template: templates.SessionTemplate
    slots: tuple[GeneratedSlot, ...]
    pending_ratings: tuple[str, ...]
    suggestions: tuple[str, ...]
    warnings: tuple[str, ...]
    policy_digest: str
    catalogue_digest: str

    @property
    def exercise_ids(self) -> tuple[str, ...]:
        return tuple(slot.exercise_id for slot in self.slots)


@dataclass(frozen=True)
class CandidatePools:
    """Eligible, ordered candidate pools for the joint evaluator."""

    template: templates.SessionTemplate
    pools: Mapping[str, tuple[str, ...]]
    main_slot: templates.Slot | None
    policy_digest: str
    catalogue_digest: str
    required_patterns: tuple[str, ...] = ()
    #: Required patterns relaxed because the surviving eligible units could not cover
    #: them. Raw policy names, in policy order; recorded so the build stays auditable.
    omitted_required_patterns: tuple[str, ...] = ()
    candidate_patterns: Mapping[str, Mapping[str, str | None]] = field(
        default_factory=dict
    )
    suggestions: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    #: Why an empty pool is empty, once per omitted slot: `cause`, a human `reason` and the
    #: counted exclusion codes. Present only for slots the caller asked to keep even when empty.
    omission: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    warnings: tuple[str, ...] = ()
    #: The registry these pools were filtered with. Later integrity checks validate the
    #: assignment against this snapshot instead of re-reading config/patterns.v1.yaml.
    pattern_registry: pattern_registry.PatternRegistry | None = None
    #: Session seed the pool ordering drew from (issue #113 stage 3).
    seed: int = PINNED_SEED
    #: Per-slot dwell ordering diagnostics (weight/draw key/rank), snapshot-bound.
    dwell_ordering: tuple[Mapping[str, Any], ...] = ()
    #: Exercises with known performance history, for choose-one ordering.
    known_history: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Candidate:
    exercise_id: str
    pattern: str
    score: float
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class _SlotChoice:
    exercise_id: str
    score: float
    reasons: tuple[str, ...]
    alternatives: tuple[str, ...]
    pending_rating: bool


@dataclass(frozen=True)
class _GenerationState:
    """Read-only inputs resolved once for a whole session-generation pass.

    Bundling the template, policy, history and weekly constraints keeps the per-slot decision
    and the final assembly on the same snapshot instead of re-querying them per slot.
    """

    policy: Any
    settings: Any
    template: Any
    catalogue_digest: str
    taxonomy: Mapping[str, Mapping[str, Any]]
    accounting: Any
    injury: Any
    stress: Any
    stress_config: Any
    suitability: Any
    active_linked: Any
    main_slot: Any
    history: Any
    volume_config: Any
    rule: Any
    week_start: str
    week_end: str
    current_spinal: float
    spinal_cap: float
    pools: dict[str, tuple[str, ...]]
    vetoed: set[str]
    registry: pattern_registry.PatternRegistry
    dwell_counts: Any
    seed: int = PINNED_SEED



def _template_for_store(store, session_type, templates_body=None):
    """Template with collection membership resolved from the build documents."""
    return templates.SessionTemplate.from_document(
        session_type,
        templates_body if templates_body is not None else store.config.session_types,
        collections_document=store.config.collections,
        entities=store.taxonomy.entities if store.taxonomy is not None else None,
        patterns_document=store.config.patterns,
    )


def _collections_for(store):
    """Validated collections from the build's documents, not from disk."""
    return resolver_policy.load_collections(
        store.config.collections,
        entities=store.taxonomy.entities if store.taxonomy is not None else None,
        patterns_document=store.config.patterns,
    )


def _prepare_generation(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    session_type: str,
    policy: resolver_policy.ResolverPolicy | None,
    settings: ResolverSettings | None,
    context: RuleContext | None,
    runtime: settings_profile.FeatureSettings | None,
    templates_body: str | None = None,
    seed: int = PINNED_SEED,
) -> _GenerationState:
    """Load every input the slot decisions share, once per session.

    The context, policy and runtime values are optional precomputed inputs for tests and
    forecast callers; when absent they are loaded from the store. This function never writes.
    """
    if session_type not in templates.SESSION_TYPES:
        raise GenerationError(
            f"unknown session type {session_type!r}", session_type=str(session_type)
        )
    policy = _policy_for_store(store, policy)
    settings = settings or store.resolver_settings
    runtime = runtime or store.features
    assert runtime is not None
    if context is None:
        context = RuleContext.from_view(
            store,
            end=for_date,
            rep_ranges=templates.all_rep_ranges(
                body=store.config.session_types,
                collections_document=store.config.collections,
                entities=store.taxonomy.entities if store.taxonomy is not None else None,
                patterns_document=store.config.patterns,
            ),
            spinal_cap=runtime.spinal_cap,
            spinal_costs=runtime.spinal_costs,
            entities=store.taxonomy.entities if store.taxonomy is not None else None,
            decay=runtime.decay,
            e1rm_rep_caps=(
                runtime.thresholds.e1rm_max_reliable_reps,
                runtime.thresholds.e1rm_max_usable_reps,
            ),
        )
    template = _template_for_store(store, session_type, templates_body)
    catalogue_digest = _collections_for(store).digest()
    taxonomy = (
        store.taxonomy.entities if store.taxonomy is not None else exercises.taxonomy().entities
    )
    registry = pattern_registry.registry_from_config(
        getattr(store.config, "patterns", None), entities=taxonomy
    )
    accounting = context.prior_to(for_date)
    injury = store.injury_signal(ramp_week=context.block_week_index)
    stress_document = store.config.stress
    stress_config = (
        recent_stress.StressConfig.from_document(stress_document)
        if stress_document is not None
        else None
    )
    stress = recent_stress.compute(
        context.sets, for_date, config=stress_config, entities=taxonomy
    )
    suitability = store.exercise_suitability(as_of=for_date)
    active_linked = injury_signal.excluded_exercises(injury)
    main_slot = _main_slot(template, taxonomy)
    history = store.choice_history(session_type, for_date)
    volume_config = runtime.volume
    rule = _spinal_rule(store.config.rule_document)
    week_start, week_end = _week_bounds(for_date)
    current_spinal = _weekly_spinal_cost(rule, accounting, week_start)
    spinal_cap = _spinal_cap(context, rule)

    pools: dict[str, tuple[str, ...]] = {}
    all_candidates: set[str] = set()
    for slot in template.slots:
        candidates = _candidate_ids(slot)
        pools[slot.id] = candidates
        all_candidates.update(candidates)
    veto_report = store.constraints(sorted(all_candidates))
    vetoed = {exercise_id for exercise_id, _reason in veto_report.vetoes}

    dwell_counts = store.dwell_counts()
    return _GenerationState(
        policy=policy,
        settings=settings,
        template=template,
        catalogue_digest=catalogue_digest,
        taxonomy=taxonomy,
        accounting=accounting,
        injury=injury,
        stress=stress,
        stress_config=stress_config,
        suitability=suitability,
        active_linked=active_linked,
        main_slot=main_slot,
        history=history,
        volume_config=volume_config,
        rule=rule,
        week_start=week_start,
        week_end=week_end,
        current_spinal=current_spinal,
        spinal_cap=spinal_cap,
        pools=pools,
        vetoed=vetoed,
        registry=registry,
        dwell_counts=dwell_counts,
        seed=int(seed),
    )


def _best_choose_one_candidate(
    ranked_by_slot: Mapping[str, Sequence[_Candidate]],
    *,
    seed: int = PINNED_SEED,
    group: str = "choose_one",
) -> tuple[str, _Candidate] | None:
    """The joint choose_one winner: highest-ranked candidate across alternatives.

    `_rank` is best-first and a higher score is better (`_rank_key` sorts
    by `-score`), so the winner is the alternative whose head candidate
    has the highest score. Issue #113 stage 2 regression: an inverted
    comparison here would pick the worst alternative. An exact score tie
    breaks by the seeded assignment key for the (slot, exercise) pair
    (stage 3), then canonical ids — never by config/mapping order.
    """
    heads = [
        (slot_id, ranked[0])
        for slot_id, ranked in ranked_by_slot.items()
        if ranked
    ]
    if not heads:
        return None
    return min(
        heads,
        key=lambda item: (
            -item[1].score,
            dwell_feature.assignment_tie_key(
                seed=seed, assignment=((item[0], item[1].exercise_id),)
            ),
            item[0],
            item[1].exercise_id,
        ),
    )


def _select_slots(
    state: _GenerationState,
    session_type: str,
    for_date: str,
) -> tuple[dict[str, str], dict[str, _SlotChoice], list[str], list[str]]:
    """Choose one exercise per template slot and return the choices and their warnings.

    A `choose_one` group is a single search unit (issue #113 stage 2):
    every alternative's eligible candidates are dwell/rotation-filtered
    and ranked with their own slot, and exactly one (slot, exercise)
    pair is chosen jointly across the group — the alternative is never
    preselected before its candidates are compared. The production
    beam searches the same unit jointly with the rest of the session;
    this reference path ranks the unit against the slots selected so
    far. A slot with no automatically eligible candidate fails the
    session rather than substituting silently; the error names the
    slot, its default and any suggestion that needs a rating.
    """
    template = state.template
    main_slot = state.main_slot
    pools = state.pools
    policy = state.policy
    settings = state.settings
    taxonomy = state.taxonomy
    accounting = state.accounting
    injury = state.injury
    stress = state.stress
    stress_config = state.stress_config
    suitability = state.suitability
    active_linked = state.active_linked
    history = state.history
    volume_config = state.volume_config
    rule = state.rule
    week_start = state.week_start
    week_end = state.week_end
    current_spinal = state.current_spinal
    spinal_cap = state.spinal_cap
    vetoed = state.vetoed
    dwell_counts = state.dwell_counts
    selected: dict[str, str] = {}
    choices: dict[str, _SlotChoice] = {}
    warnings: list[str] = list(
        _disabled_required_warnings(policy, session_type, state.registry)
    )
    suggestions: list[str] = []

    def rank_slot(slot, index):
        """Eligible, dwell/rotation-filtered ranked candidates for one slot.

        Returns (ranked, slot_suggestions, rotation_note) or None when
        the slot is skipped because every permitted pattern is disabled.
        """
        role = _slot_role(slot, main_slot)
        pool = pools[slot.id]
        permitted = _permitted_patterns(slot, role, policy, main_slot, taxonomy)
        last_id, _sessions_since_change = _last_choice(history, index)
        auto, slot_suggestions, _exclusions = _classify_candidates(
            pool, permitted, vetoed, active_linked, suitability, settings, taxonomy,
            state.registry,
        )
        if not auto and _slot_disabled_only(
            slot, pool, permitted, state.registry, taxonomy
        ):
            warnings.append(
                f"{slot.id}: skipped; every permitted pattern is disabled"
            )
            return None, slot_suggestions, None
        unrated_suggestions = [item for item in slot_suggestions if item not in suitability]
        if not auto and unrated_suggestions:
            # Carry only unrated suggestions into the preview; pending_rating remains true
            # until the athlete rates one. will_do/feels_bad blocks stay suggestion-only.
            auto = list(unrated_suggestions)
            warnings.append(
                f"{slot.id}: no rated candidate; suggesting {sorted(unrated_suggestions)} for rating"
            )
        if auto and not slot.power:
            auto, dwell_fallback = _apply_dwell_exclusion(
                auto, dwell_counts, settings.dwell_target
            )
            if dwell_fallback:
                warnings.append(
                    f"{slot.id}: every candidate is at or above the dwell target "
                    f"{settings.dwell_target}; used the best remaining"
                )
        # Reference path only: the production pool folds the last choice's
        # weight continuously (features.dwell.order_pool); this diagnostic
        # generator keeps its exclusion shape but draws from the same
        # candidate-stable seeded unit, never from date/session type.
        rotation_draw = (
            dwell_feature.candidate_unit(
                seed=state.seed, unit_id=slot.id, exercise_id=last_id
            )
            if last_id is not None
            else 1.0
        )
        rotate = bool(
            last_id is not None
            and (
                settings.dwell_probability >= 1.0
                or rotation_draw < settings.dwell_probability
            )
        )
        candidates = [c for c in auto if not (rotate and c == last_id)]
        if auto and not candidates:
            candidates = list(auto)
        if not candidates:
            return (), slot_suggestions, None
        ranked = _rank(
            candidates, slot, selected, template, accounting, injury,
            stress, stress_config, suitability, dwell_counts, settings,
            volume_config, policy, rule, taxonomy, current_spinal, spinal_cap,
            last_id, week_start, week_end,
        )
        rotation_note = (
            f"rotation draw {rotation_draw:.3f} < probability "
            f"{settings.dwell_probability:.2f}; previous {last_id} excluded"
            if rotate else None
        )
        return ranked, slot_suggestions, rotation_note

    handled_groups: set[str] = set()
    for index, slot in enumerate(template.slots):
        group = template.group_of(slot.id)
        if group is not None:
            if group in handled_groups:
                continue
            handled_groups.add(group)
            alternatives = dict(template.choose_one)[group]
            ranked_by_slot: dict[str, tuple[_Candidate, ...]] = {}
            rotation_notes: dict[str, str | None] = {}
            for alt_id in alternatives:
                alt_index, alt_slot = next(
                    (i, item) for i, item in enumerate(template.slots)
                    if item.id == alt_id
                )
                ranked, slot_suggestions, rotation_note = rank_slot(
                    alt_slot, alt_index
                )
                for candidate in slot_suggestions:
                    if candidate not in suggestions:
                        suggestions.append(candidate)
                if ranked:
                    ranked_by_slot[alt_id] = ranked
                    rotation_notes[alt_id] = rotation_note
            best = _best_choose_one_candidate(
                ranked_by_slot, seed=state.seed, group=group
            )
            if best is None:
                warnings.append(
                    f"choose_one {group}: skipped; no usable alternative"
                )
                continue
            best_alt, chosen_candidate = best
            warnings.append(f"choose_one {group}: chose {best_alt}")
            reasons = chosen_candidate.reasons
            rotation_note = rotation_notes.get(best_alt)
            if rotation_note:
                reasons = (rotation_note,) + reasons
            runners_up = sorted(
                (
                    (alt_id, candidate)
                    for alt_id, ranked in ranked_by_slot.items()
                    for candidate in ranked
                    if not (
                        alt_id == best_alt
                        and candidate.exercise_id == chosen_candidate.exercise_id
                    )
                ),
                key=lambda item: (
                    -item[1].score,
                    dwell_feature.assignment_tie_key(
                        seed=state.seed,
                        assignment=((item[0], item[1].exercise_id),),
                    ),
                    item[0],
                    item[1].exercise_id,
                ),
            )
            runners_up = [candidate for _alt_id, candidate in runners_up]
            selected[best_alt] = chosen_candidate.exercise_id
            choices[best_alt] = _SlotChoice(
                exercise_id=chosen_candidate.exercise_id,
                score=chosen_candidate.score,
                reasons=reasons,
                alternatives=tuple(
                    dict.fromkeys(c.exercise_id for c in runners_up)
                )[:5],
                pending_rating=_pending_rating(
                    chosen_candidate.exercise_id, suitability, settings
                ),
            )
            continue
        ranked, slot_suggestions, rotation_note = rank_slot(slot, index)
        for candidate in slot_suggestions:
            if candidate not in suggestions:
                suggestions.append(candidate)
        if ranked is None:
            continue
        if not ranked:
            hint = (
                f"; suggestions require confirmation: {sorted(slot_suggestions)}"
                if slot_suggestions
                else ""
            )
            raise GenerationError(
                f"{session_type}/{slot.id}: no automatically eligible candidate"
                f"{hint}",
                session_type=session_type,
                slot_id=slot.id,
            )
        chosen_candidate = ranked[0]
        reasons = chosen_candidate.reasons
        if rotation_note:
            reasons = (rotation_note,) + reasons
        selected[slot.id] = chosen_candidate.exercise_id
        choices[slot.id] = _SlotChoice(
            exercise_id=chosen_candidate.exercise_id,
            score=chosen_candidate.score,
            reasons=reasons,
            alternatives=tuple(
                candidate.exercise_id
                for candidate in ranked
                if candidate.exercise_id != chosen_candidate.exercise_id
            )[:5],
            pending_rating=_pending_rating(
                chosen_candidate.exercise_id, suitability, settings
            ),
        )

    return selected, choices, warnings, suggestions


def _assemble_generated_session(
    state: _GenerationState,
    session_type: str,
    for_date: str,
    selected: dict[str, str],
    choices: dict[str, _SlotChoice],
    warnings: list[str],
    suggestions: list[str],
) -> GeneratedSession:
    """Repair required-pattern coverage and assemble the immutable generated session."""
    template = state.template
    main_slot = state.main_slot
    pools = state.pools
    catalogue_digest = state.catalogue_digest
    policy = state.policy
    settings = state.settings
    suitability = state.suitability
    dwell_counts = state.dwell_counts
    vetoed = state.vetoed
    active_linked = state.active_linked
    taxonomy = state.taxonomy
    accounting = state.accounting
    injury = state.injury
    stress = state.stress
    stress_config = state.stress_config
    volume_config = state.volume_config
    rule = state.rule
    current_spinal = state.current_spinal
    spinal_cap = state.spinal_cap
    week_start = state.week_start
    week_end = state.week_end
    selected, choices, repair_warnings = _repair_required(
        template, main_slot, pools, selected, choices, policy, suitability, dwell_counts,
        vetoed, active_linked, taxonomy, settings, accounting, injury,
        stress, stress_config, volume_config, rule, current_spinal, spinal_cap, session_type,
        week_start, week_end, registry=state.registry, seed=state.seed,
    )
    warnings.extend(repair_warnings)
    _validate_spinal(
        rule, accounting, template, selected, for_date, spinal_cap, session_type
    )

    generated_slots = tuple(
        GeneratedSlot(
            slot_id=slot.id,
            exercise_id=selected[slot.id],
            pattern=_pattern(selected[slot.id], taxonomy),
            score=choices[slot.id].score,
            reasons=choices[slot.id].reasons,
            alternatives=choices[slot.id].alternatives,
            pending_rating=choices[slot.id].pending_rating,
        )
        for slot in template.slots if slot.id in selected
    )
    generated_template = replace(
        template,
        slots=tuple(
            replace(slot, default_exercise=selected[slot.id], members=(selected[slot.id],))
            for slot in template.slots if slot.id in selected
        ),
        choose_one=(),
    )
    pending_unique = tuple(
        dict.fromkeys(slot.exercise_id for slot in generated_slots if slot.pending_rating)
    )
    return GeneratedSession(
        for_date=for_date,
        session_type=session_type,
        template=generated_template,
        slots=generated_slots,
        pending_ratings=pending_unique,
        suggestions=tuple(suggestions),
        warnings=tuple(warnings),
        policy_digest=policy.digest,
        catalogue_digest=catalogue_digest,
    )






def generate(
    conn,
    *,
    for_date: str,
    session_type: str,
    policy: resolver_policy.ResolverPolicy | None = None,
    settings: ResolverSettings | None = None,
    context: RuleContext | None = None,
    runtime: settings_profile.FeatureSettings | None = None,
    templates_body: str | None = None,
    seed: int = PINNED_SEED,
) -> GeneratedSession:
    """Choose a complete exercise list for one session.

    The caller supplies the date and session type. The context and runtime values are
    optional precomputed inputs for tests and forecast callers; when absent they are loaded
    from the store. This function never writes to the store. It is the reference assembly
    path: production builds dispatch through ``engine.build_prescription``.
    """
    state = _prepare_generation(
        StoreView.from_connection(conn, for_date),
        for_date=for_date,
        session_type=session_type,
        policy=policy,
        settings=settings,
        context=context,
        runtime=runtime,
        templates_body=templates_body,
        seed=seed,
    )
    selected, choices, warnings, suggestions = _select_slots(
        state, session_type, for_date
    )
    return _assemble_generated_session(
        state, session_type, for_date, selected, choices, warnings, suggestions,
    )

def _dwell_ordered_pool(
    candidates: Sequence[str],
    *,
    slot_id: str,
    patterns: Mapping[str, str | None],
    counts: Mapping[str, int],
    last_used: Mapping[str, str],
    settings: ResolverSettings,
    seed: int = PINNED_SEED,
    last_choice_hint: str | None = None,
    variant: str = "full",
) -> list[str]:
    """Order one eligible pool by the seeded dwell rule (issue #113 stage 3).

    Production precedence is structural class (classes with a known-history
    candidate first, then pattern name), then the seeded weighted draw within
    the class: weight ``exploration_floor + f(count)``, the slot's last choice
    folded by ``1 - probability``, Efraimidis-Spirakis keys keyed by
    (seed, slot id, exercise id). The draw never crosses a structural class
    or overrides eligibility/coverage, and input pool order is irrelevant.

    The non-production variants exist only for the dwell A/B comparison:
    ``cap`` is canonical-id order with no dwell ordering, ``cap_draw`` is the
    seeded draw with the factor removed (floor weight only), and
    ``pure_factor`` is the rejected factor-only order that crosses classes.
    """
    if variant not in {"cap", "cap_draw", "full", "pure_factor"}:
        raise ValueError(f"unknown dwell variant {variant!r}")
    if variant == "cap":
        return sorted(dict.fromkeys(candidates))
    if variant == "pure_factor":
        return sorted(
            dict.fromkeys(candidates),
            key=lambda exercise_id: (
                -dwell_feature.factor(
                    int(counts.get(exercise_id, 0)), settings.dwell_tau
                ),
                exercise_id,
            ),
        )
    effective_counts = (
        {exercise_id: 0 for exercise_id in candidates}
        if variant == "cap_draw"
        else counts
    )
    return dwell_feature.order_pool(
        candidates,
        seed=int(seed),
        unit_id=slot_id,
        patterns=patterns,
        counts=effective_counts,
        last_used=last_used,
        tau=settings.dwell_tau,
        exploration_floor=settings.dwell_exploration_floor,
        probability=settings.dwell_probability,
        last_choice_hint=last_choice_hint,
    )


def _order_candidate_pools(
    template: templates.SessionTemplate,
    *,
    main_slot,
    auto_by_slot: Mapping[str, Sequence[str]],
    raw_pools: Mapping[str, Sequence[str]],
    vetoed: set[str],
    active_linked: Set[str],
    suitability,
    policy,
    taxonomy,
    choice_history,
    dwell_counts,
    last_used,
    settings,
    injury,
    for_date: str,
    session_type: str,
    dwell_variant: str,
    registry=None,
    seed: int = PINNED_SEED,
) -> tuple[
    dict[str, tuple[str, ...]],
    dict[str, tuple[str, ...]],
    dict[str, Mapping[str, Any]],
    tuple[Mapping[str, Any], ...],
]:
    """Order each slot's eligible candidates and record suggestions and empty-pool causes.

    Ordering is the seeded dwell rule (structural class, then weighted draw);
    injury load is an evaluator hierarchy component, not a pool sort key. A
    slot left with no ordered candidate records an omission diagnostic so a
    fallback can name why, instead of appearing as a silent empty pool.
    """
    ordered: dict[str, tuple[str, ...]] = {}
    suggestions_by_slot: dict[str, tuple[str, ...]] = {}
    omission: dict[str, Mapping[str, Any]] = {}
    dwell_ordering: list[Mapping[str, Any]] = []
    for index, slot in enumerate(template.slots):
        auto = list(auto_by_slot[slot.id])
        role = _slot_role(slot, main_slot)
        permitted = _permitted_patterns(slot, role, policy, main_slot, taxonomy)
        hint, _sessions_since_change = _last_choice(choice_history, index)
        patterns = {
            exercise_id: _pattern_key(exercise_id, taxonomy, registry)
            for exercise_id in auto
        }
        ordered[slot.id] = tuple(_dwell_ordered_pool(
            auto,
            slot_id=slot.id,
            patterns=patterns,
            counts=dwell_counts,
            last_used=last_used,
            settings=settings,
            seed=seed,
            last_choice_hint=hint,
            variant=dwell_variant,
        ))
        dwell_ordering.append({
            "slot_id": slot.id,
            "seed_used": int(seed),
            "entries": dwell_feature.ordering_entries(
                ordered[slot.id],
                seed=int(seed),
                unit_id=slot.id,
                patterns=patterns,
                counts=dwell_counts,
                last_used=last_used,
                tau=settings.dwell_tau,
                exploration_floor=settings.dwell_exploration_floor,
                probability=settings.dwell_probability,
                last_choice_hint=hint,
            ),
        })
        _auto_check, suggestions, exclusions = _classify_candidates(
            raw_pools[slot.id],
            permitted,
            vetoed,
            active_linked,
            suitability,
            settings,
            taxonomy,
            registry,
        )
        suggestions_by_slot[slot.id] = tuple(suggestions)
        if not ordered[slot.id]:
            omission[slot.id] = _omission_diagnostic(
                raw_pools[slot.id], permitted, vetoed, active_linked, suitability,
                settings, taxonomy, exclusions, registry,
            )
    return ordered, suggestions_by_slot, omission, tuple(dwell_ordering)


def candidate_pools(
    conn=None,
    *,
    for_date: str,
    session_type: str,
    policy: resolver_policy.ResolverPolicy | None = None,
    settings: ResolverSettings | None = None,
    context: RuleContext | None = None,
    ramp_week: int | None = None,
    collections: Any | None = None,
    injury: injury_signal.InjurySignal | None = None,
    suitability: Mapping[str, dict] | None = None,
    dwell_counts: Mapping[str, int] | None = None,
    template: templates.SessionTemplate | None = None,
    dwell_variant: str = "full",
    allow_empty_slots: bool = False,
    templates_body: str | None = None,
    store: StoreView | DocumentView | None = None,
    seed: int = PINNED_SEED,
) -> CandidatePools:
    """Return eligible candidate pools for the joint beam.

    `store` is the caller's read seam when it already has one; without it the view is built
    from the connection for this date.
    """
    return candidate_pools_from_store(
        store if store is not None else StoreView.from_connection(conn, for_date),
        for_date=for_date,
        session_type=session_type,
        policy=policy,
        settings=settings,
        context=context,
        ramp_week=ramp_week,
        collections=collections,
        injury=injury,
        suitability=suitability,
        dwell_counts=dwell_counts,
        template=template,
        dwell_variant=dwell_variant,
        allow_empty_slots=allow_empty_slots,
        templates_body=templates_body,
        seed=seed,
    )


def _policy_for_store(store, policy=None):
    """The resolver policy from the build's documents when the caller has not supplied one."""
    if policy is not None:
        return policy
    if getattr(store, "config", None) is not None:
        return resolver_policy.ResolverPolicy.from_text(
            store.config.resolver_policy,
            entities=store.taxonomy.entities if store.taxonomy is not None else None,
            templates_body=store.config.session_types,
            collections_document=store.config.collections,
            patterns_document=store.config.patterns,
        )
    return resolver_policy.ResolverPolicy.load()


def candidate_pools_from_store(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    session_type: str,
    policy: resolver_policy.ResolverPolicy | None = None,
    settings: ResolverSettings | None = None,
    context: RuleContext | None = None,
    ramp_week: int | None = None,
    collections: Any | None = None,
    injury: injury_signal.InjurySignal | None = None,
    suitability: Mapping[str, dict] | None = None,
    dwell_counts: Mapping[str, int] | None = None,
    template: templates.SessionTemplate | None = None,
    dwell_variant: str = "full",
    allow_empty_slots: bool = False,
    templates_body: str | None = None,
    seed: int = PINNED_SEED,
) -> CandidatePools:
    """Return eligible candidate pools for the joint beam.

    Only candidates that pass the same hard eligibility, injury, suitability, can_do and dwell
    rules as generate() are returned. Pool order is the seeded dwell ordering
    (structural class, then weighted draw keyed by seed/slot/exercise); a slot
    whose candidates are all at or above the dwell target keeps them. Direct
    callers pin ``seed`` by default; production resolves override/stored/entropy
    once per prescription and passes it in.

    Step 2's independent _score/_rank ordering is intentionally not applied here. Step 4's joint
    evaluator is authoritative for assignment quality; candidate order supplies beam rank
    cost and the seeded final tie-break. No Step 2 objective is double-counted.

    Eligibility reads exactly one dated field from the rule context: the ramp week. A caller
    that has no context pays only for that field (dated_state), never for the whole-history
    RuleContext -- five of those builds were the production availability check's dominant
    cost. The ramp_week and the precomputed eligibility inputs let a loop share one read
    across identities instead of re-reading the collections, the injury signal, the ratings and
    the dwell counters four times.
    """
    if session_type not in templates.SESSION_TYPES and template is None:
        raise GenerationError(
            f"unknown session type {session_type!r}", session_type=str(session_type)
        )
    policy = _policy_for_store(store, policy)
    settings = settings or store.resolver_settings
    if ramp_week is None:
        ramp_week = (
            context.block_week_index
            if context is not None
            else store.dated_state().block_week_index
        )
    template = template or _template_for_store(store, session_type, templates_body)
    if template.slots and any(
        slot.collection is not None and not slot.members for slot in template.slots
    ):
        template = templates.resolve_collections(
            template,
            store.config.collections,
            entities=store.taxonomy.entities if store.taxonomy is not None else None,
            patterns_document=store.config.patterns,
        )
    catalogue_digest = (
        collections.digest() if collections is not None else _collections_for(store).digest()
    )
    taxonomy = (
        store.taxonomy.entities if store.taxonomy is not None else exercises.taxonomy().entities
    )
    registry = _registry_for(store, taxonomy)
    if injury is None:
        injury = store.injury_signal(ramp_week=ramp_week)
    if suitability is None:
        suitability = store.exercise_suitability(as_of=for_date)
    # A level-1 flare excludes direct links only; level 2-3 excludes every linked lift.
    active_linked = injury_signal.excluded_exercises(injury)
    main_slot = _main_slot(template, taxonomy)
    if dwell_counts is None:
        dwell_counts = store.dwell_counts()
    last_used = store.last_used(before_date=for_date)
    choice_history = store.choice_history(session_type, for_date)

    raw_pools: dict[str, tuple[str, ...]] = {}
    all_candidates: set[str] = set()
    for slot in template.slots:
        candidates = _candidate_ids(slot)
        raw_pools[slot.id] = candidates
        all_candidates.update(candidates)
    vetoed = {
        exercise_id
        for exercise_id, _reason in store.constraints(sorted(all_candidates)).vetoes
    }

    available, reason, auto_by_slot, required_patterns, relaxed_required = _structure_check(
        template, policy, main_slot, raw_pools, vetoed, active_linked,
        suitability, dwell_counts, settings, taxonomy, registry,
    )
    if not available and not allow_empty_slots:
        raise GenerationError(
            f"{session_type}: {reason}", session_type=session_type
        )

    ordered, suggestions_by_slot, omission, dwell_ordering = _order_candidate_pools(
        template,
        main_slot=main_slot,
        auto_by_slot=auto_by_slot,
        raw_pools=raw_pools,
        vetoed=vetoed,
        active_linked=active_linked,
        suitability=suitability,
        policy=policy,
        taxonomy=taxonomy,
        choice_history=choice_history,
        dwell_counts=dwell_counts,
        last_used=last_used,
        settings=settings,
        injury=injury,
        for_date=for_date,
        session_type=session_type,
        dwell_variant=dwell_variant,
        registry=registry,
        seed=seed,
    )
    # Slots emptied solely by pattern disablement are skipped with a warning,
    # not a build failure: prune them from the template the beam searches.
    pool_warnings = list(_disabled_required_warnings(policy, session_type, registry))
    if relaxed_required:
        pool_warnings.append(
            "required pattern(s) " + ", ".join(relaxed_required)
            + " relaxed: the remaining eligible slots cannot cover them"
        )
    kept_slots = []
    for slot in template.slots:
        if not ordered.get(slot.id) and _slot_disabled_only(
            slot, raw_pools[slot.id],
            _permitted_patterns(
                slot, _slot_role(slot, main_slot), policy, main_slot, taxonomy
            ),
            registry, taxonomy,
        ):
            pool_warnings.append(
                f"{slot.id}: skipped; every permitted pattern is disabled"
            )
            continue
        kept_slots.append(slot)
    if len(kept_slots) != len(template.slots):
        template = template.pruned({slot.id for slot in kept_slots})
        ordered = {slot.id: ordered[slot.id] for slot in kept_slots}
        kept_ids = {slot.id for slot in kept_slots}
        dwell_ordering = tuple(
            row for row in dwell_ordering if row["slot_id"] in kept_ids
        )

    return CandidatePools(
        template=template,
        pools=ordered,
        main_slot=main_slot,
        policy_digest=policy.digest,
        catalogue_digest=catalogue_digest,
        required_patterns=required_patterns,
        omitted_required_patterns=relaxed_required,
        candidate_patterns={
            slot.id: {
                exercise_id: _pattern_key(exercise_id, taxonomy, registry)
                for exercise_id in ordered[slot.id]
            }
            for slot in template.slots
        },
        suggestions=suggestions_by_slot,
        omission=omission,
        warnings=tuple(pool_warnings),
        pattern_registry=registry,
        seed=int(seed),
        dwell_ordering=dwell_ordering,
        known_history=frozenset(last_used),
    )


def _required_pattern_keys(
    policy: resolver_policy.ResolverPolicy,
    session_type: str,
    registry: pattern_registry.PatternRegistry | None = None,
) -> tuple[str, ...]:
    """Required coverage keys; disabled required patterns are ignored (with warnings
    surfaced by callers via `_disabled_required_warnings`)."""
    return tuple(
        volume.volume_target_key(pattern, registry=registry, unregistered="raw")
        for pattern in policy.required_patterns[session_type]
        if registry is None or pattern not in registry.entries or registry.is_enabled(pattern)
    )


def _disabled_required_warnings(
    policy: resolver_policy.ResolverPolicy,
    session_type: str,
    registry: pattern_registry.PatternRegistry,
) -> tuple[str, ...]:
    return tuple(
        f"required pattern {pattern!r} is disabled; coverage requirement ignored"
        for pattern in policy.required_patterns.get(session_type, ())
        if pattern in registry.entries and not registry.is_enabled(pattern)
    )


def _registry_for(store, taxonomy) -> pattern_registry.PatternRegistry:
    return pattern_registry.registry_from_config(
        getattr(getattr(store, "config", None), "patterns", None), entities=taxonomy
    )


def _slot_disabled_only(slot, pool, permitted, registry, taxonomy) -> bool:
    """True when enablement alone leaves the slot no permitted candidate."""
    if not permitted:
        return False
    if all(not registry.is_enabled(pattern) for pattern in permitted):
        return True
    permitted_candidates = [
        item for item in pool if _pattern(item, taxonomy) in permitted
    ]
    return bool(permitted_candidates) and all(
        not registry.exercise_enabled(item, taxonomy)
        for item in permitted_candidates
    )


def _patterns_assignable(
    required: Sequence[str], patterns_by_slot: Mapping[str, set[str]]
) -> bool:
    """Small deterministic bipartite match: each required pattern needs a distinct slot."""
    matching: dict[str, str] = {}

    def assign(key: str, seen: set[str]) -> bool:
        for slot_id in sorted(patterns_by_slot):
            if slot_id in seen or key not in patterns_by_slot[slot_id]:
                continue
            seen.add(slot_id)
            if slot_id not in matching or assign(matching[slot_id], seen):
                matching[slot_id] = key
                return True
        return False

    return all(assign(key, set()) for key in required)


def patterns_assignable(
    required: Sequence[str], patterns_by_slot: Mapping[str, set[str]]
) -> bool:
    """Public structural matching contract shared with the bounded beam."""
    return _patterns_assignable(required, patterns_by_slot)


def _structure_check(
    template: templates.SessionTemplate,
    policy: resolver_policy.ResolverPolicy,
    main_slot: templates.Slot | None,
    pools: Mapping[str, Sequence[str]],
    vetoed: set[str],
    active_injury: Set[str],
    suitability: Mapping[str, Mapping[str, Any]],
    dwell_counts: Mapping[str, int],
    settings: ResolverSettings,
    taxonomy: Mapping[str, Mapping[str, Any]],
    registry: pattern_registry.PatternRegistry | None = None,
) -> tuple[bool, str, dict[str, list[str]], tuple[str, ...], tuple[str, ...]]:
    """One authoritative automatic-candidate and slot-pattern feasibility check.

    Required patterns the surviving eligible units cannot cover are relaxable when the
    template structurally contains them (for example every horizontal-pull candidate is
    injury-excluded while the row slot survives on rear-delt work, or one choose-one unit
    is the only cover for two requirements); the relaxed raw names are returned separately.
    A pattern the template cannot structurally cover is kept and still blocks the session.
    """
    auto_by_slot: dict[str, list[str]] = {}
    empty_slot: str | None = None
    for slot in template.slots:
        role = _slot_role(slot, main_slot)
        permitted = _permitted_patterns(slot, role, policy, main_slot, taxonomy)
        auto, suggestions, _exclusions = _classify_candidates(
            pools[slot.id], permitted, vetoed, active_injury, suitability, settings,
            taxonomy, registry,
        )
        # A suggestion-only slot is a provisional preview candidate, not an automatic
        # selection. It lets the athlete see and rate the proposed lift instead of losing
        # the whole session family before the rating UI can appear. Start remains gated.
        if not auto:
            auto = [item for item in suggestions if item not in suitability]
        if not auto:
            # Keep evaluating the remaining slots: a caller that explicitly allows a
            # minimum session needs to know every slot that has no eligible candidate.
            auto_by_slot[slot.id] = []
            if registry is not None and _slot_disabled_only(
                slot, pools[slot.id], permitted, registry, taxonomy
            ):
                continue
            if empty_slot is None and template.group_of(slot.id) is None:
                empty_slot = slot.id
            continue
        if not slot.power:
            auto, _fallback = _apply_dwell_exclusion(
                auto, dwell_counts, settings.dwell_target
            )
        auto_by_slot[slot.id] = auto

    patterns_by_slot = {}
    for slot_id, auto in auto_by_slot.items():
        group = template.group_of(slot_id)
        key_id = f"choose_one:{group}" if group else slot_id
        bucket = patterns_by_slot.setdefault(key_id, set())
        for exercise_id in auto:
            key = _pattern_key(exercise_id, taxonomy, registry)
            if key is not None:
                bucket.add(key)
    required, relaxed = _effective_required_patterns(
        template, policy, pools, patterns_by_slot, taxonomy, registry,
    )
    if empty_slot is not None:
        return (
            False,
            f"slot {empty_slot!r}: no automatically eligible candidate",
            auto_by_slot,
            required,
            relaxed,
        )
    # A group with no usable alternative at all is an empty slot.
    for group, alternatives in template.choose_one:
        if not any(auto_by_slot.get(alt) for alt in alternatives):
            return (
                False,
                f"choose_one group {group!r}: no automatically eligible candidate",
                auto_by_slot,
                required,
                relaxed,
            )
    if not _patterns_assignable(required, patterns_by_slot):
        missing = [
            key
            for key in required
            if not any(key in patterns for patterns in patterns_by_slot.values())
        ]
        detail = f" (missing pattern {missing[0]!r})" if missing else ""
        return (
            False,
            f"required patterns cannot be assigned to distinct slots{detail}",
            auto_by_slot,
            required,
            relaxed,
        )
    return True, "", auto_by_slot, required, relaxed


def _effective_required_patterns(
    template: templates.SessionTemplate,
    policy: resolver_policy.ResolverPolicy,
    pools: Mapping[str, Sequence[str]],
    patterns_by_slot: Mapping[str, set[str]],
    taxonomy: Mapping[str, Mapping[str, Any]],
    registry: pattern_registry.PatternRegistry | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Required volume keys still coverable by eligible pools, and relaxed raw names.

    A required pattern is relaxed when its key is structurally present in the template's
    pools but the surviving eligible units cannot match it to a distinct slot alongside the
    patterns already kept (for example every horizontal-pull candidate is injury-excluded,
    or one choose-one group is the only cover for two unrelated requirements). Kept patterns
    are normalised to their volume-target keys; relaxed names stay as the policy wrote them
    so the omission note and validity check compare the same vocabulary.
    """
    required_raw = [
        pattern
        for pattern in policy.required_patterns.get(template.session_type, ())
        if registry is None
        or pattern not in registry.entries
        or registry.is_enabled(pattern)
    ]
    structural_keys = {
        key
        for slot in template.slots
        for exercise_id in pools.get(slot.id, ())
        if (key := _pattern_key(exercise_id, taxonomy, registry)) is not None
    }
    kept_keys: list[str] = []
    matchable_keys: list[str] = []
    relaxed: list[str] = []
    for pattern in required_raw:
        key = volume.volume_target_key(pattern, registry=registry, unregistered="raw")
        if key not in structural_keys:
            kept_keys.append(key)
            continue
        trial = [*matchable_keys, key]
        if _patterns_assignable(trial, patterns_by_slot):
            kept_keys.append(key)
            matchable_keys.append(key)
        else:
            relaxed.append(pattern)
    return tuple(kept_keys), tuple(relaxed)


def required_pattern_violations(
    template: templates.SessionTemplate,
    assignment: Mapping[str, str],
    policy: resolver_policy.ResolverPolicy,
    taxonomy: Mapping[str, Mapping[str, Any]],
    registry: pattern_registry.PatternRegistry | None = None,
) -> tuple[str, ...]:
    """Return structural violations for one complete assignment.

    This applies the same distinct-slot matching rule used by candidate-pool feasibility, but to
    the actual selected exercises rather than the theoretical pools.
    """
    if registry is None:
        # Direct callers (tests, ad-hoc audits) can still use the shipped registry. Build
        # paths pass the registry their pools were filtered with so this check reads the
        # same enablement snapshot and never the config directory.
        registry = pattern_registry.PatternRegistry.load(entities=taxonomy)
    required = _required_pattern_keys(policy, template.session_type, registry)
    patterns_by_slot = {
        slot.id: {
            key
            for exercise_id in (assignment.get(slot.id),)
            if exercise_id is not None
            if (key := _pattern_key(exercise_id, taxonomy, registry)) is not None
        }
        for slot in template.slots
    }
    if _patterns_assignable(required, patterns_by_slot):
        return ()
    missing = [
        key
        for key in required
        if not any(key in patterns for patterns in patterns_by_slot.values())
    ]
    if missing:
        return (
            "missing required pattern(s): " + ", ".join(sorted(set(missing))),
        )
    return ("required patterns cannot be assigned to distinct slots",)


def session_availability(
    conn,
    for_date: str,
    *,
    policy: resolver_policy.ResolverPolicy | None = None,
    store: StoreView | DocumentView | None = None,
) -> dict[str, tuple[bool, str]]:
    """Pool-aware availability and the first blocking reason, per identity. Read-only.

    A session is available only when every slot has an automatically eligible candidate and the
    required patterns can be assigned to distinct permitted slots. Suggestions, unrated
    confirmation and scoring are intentionally not part of this check.
    """
    store = store if store is not None else StoreView.from_connection(conn, for_date)
    policy = _policy_for_store(store, policy)
    taxonomy = (
        store.taxonomy.entities if store.taxonomy is not None else exercises.taxonomy().entities
    )
    settings = store.resolver_settings
    # The ramp week is the only context field this check reads, so it must not build the
    # whole-history context: every "no session available" day paid seconds for that.
    ramp_week = store.dated_state().block_week_index
    suitability = store.exercise_suitability(as_of=for_date)
    injury = store.injury_signal(ramp_week=ramp_week)
    active_injury = injury_signal.excluded_exercises(injury)
    dwell_counts = store.dwell_counts()
    out: dict[str, tuple[bool, str]] = {}
    for session_type in templates.SESSION_TYPES:
        template = _template_for_store(store, session_type)
        main_slot = _main_slot(template, taxonomy)
        if main_slot is None:
            out[session_type] = (False, "no main slot is defined")
            continue
        pools = {slot.id: _candidate_ids(slot) for slot in template.slots}
        all_candidates = sorted({item for ids in pools.values() for item in ids})
        report = store.constraints(all_candidates)
        vetoed = {exercise_id for exercise_id, _reason in report.vetoes}
        available, reason, _auto, _required, _relaxed = _structure_check(
            template, policy, main_slot, pools, vetoed, active_injury,
            suitability, dwell_counts, settings, taxonomy,
            _registry_for(store, taxonomy),
        )
        out[session_type] = (available, "" if available else (reason or "unavailable"))
    return out


def main_lift_availability(
    conn,
    for_date: str,
    *,
    policy: resolver_policy.ResolverPolicy | None = None,
    store: StoreView | DocumentView | None = None,
) -> dict[str, bool]:
    """Whether each identity's main slot has at least one automatically eligible lift."""
    store = store if store is not None else StoreView.from_connection(conn, for_date)
    policy = _policy_for_store(store, policy)
    settings = store.resolver_settings
    # One ramp-week read and one eligibility snapshot shared by all four identities;
    # eligibility needs no set history, and the collections/ratings do not change per identity.
    ramp_week = store.dated_state().block_week_index
    collections = _collections_for(store)
    injury = store.injury_signal(ramp_week=ramp_week)
    suitability = store.exercise_suitability(as_of=for_date)
    dwell_counts = store.dwell_counts()
    out: dict[str, bool] = {}
    for session_type in templates.SESSION_TYPES:
        try:
            pools = candidate_pools(
                conn,
                for_date=for_date,
                session_type=session_type,
                policy=policy,
                settings=settings,
                ramp_week=ramp_week,
                collections=collections,
                injury=injury,
                suitability=suitability,
                dwell_counts=dwell_counts,
                allow_empty_slots=True,
                store=store,
            )
        except Exception:
            out[session_type] = False
            continue
        main_slot = pools.main_slot
        out[session_type] = bool(
            main_slot is not None and pools.pools.get(main_slot.id)
        )
    return out


def available_session_types(
    conn,
    for_date: str,
    *,
    policy: resolver_policy.ResolverPolicy | None = None,
    store: StoreView | DocumentView | None = None,
) -> dict[str, bool]:
    """Boolean view of session_availability for callers that need only the flag."""
    return {
        session_type: available
        for session_type, (available, _reason) in session_availability(
            conn, for_date, policy=policy, store=store
        ).items()
    }


def _main_slot(
    template: templates.SessionTemplate,
    taxonomy: Mapping[str, Mapping[str, Any]] | None = None,
) -> templates.Slot | None:
    """The primary-role slot; detection never reads the default exercise."""
    return template.main_slot


def _slot_role(slot: templates.Slot, main_slot: templates.Slot | None = None) -> str:
    """Resolver role vocabulary derived from the slot's collection role."""
    if slot.role == "power":
        return "power"
    if slot.role == "primary":
        return "main"
    if slot.role == "support":
        return "secondary"
    return "accessory"


def _default_id(slot: templates.Slot) -> str | None:
    """Canonical first collection member for resolver scoring baselines.

    The fixed-template ``default_exercise`` grants no permission and does not
    influence resolver scoring; the collection's canonical first member is the
    stable baseline for unselected slots.
    """
    return slot.members[0] if slot.members else None


def _pattern(exercise_id: str, taxonomy: Mapping[str, Mapping[str, Any]]) -> str | None:
    pattern = taxonomy.get(exercise_id, {}).get("pattern")
    return str(pattern) if pattern else None


def _pattern_key(
    exercise_id: str,
    taxonomy: Mapping[str, Mapping[str, Any]],
    registry: pattern_registry.PatternRegistry | None = None,
    keys: Mapping[str, str] | None = None,
) -> str | None:
    pattern = _pattern(exercise_id, taxonomy)
    return (
        volume.volume_target_key(pattern, registry=registry, keys=keys)
        if pattern else None
    )


def _collection_patterns(
    slot: templates.Slot, taxonomy: Mapping[str, Mapping[str, Any]]
) -> set[str]:
    return {
        pattern
        for exercise_id in slot.members
        if (pattern := _pattern(exercise_id, taxonomy)) is not None
    }


def _permitted_patterns(
    slot: templates.Slot,
    role: str | None = None,
    policy: resolver_policy.ResolverPolicy | None = None,
    main_slot: templates.Slot | None = None,
    taxonomy: Mapping[str, Mapping[str, Any]] | None = None,
) -> set[str]:
    """Patterns present in the slot's collection; membership is the permission."""
    return _collection_patterns(slot, taxonomy or {})


def _pattern_allowed(
    exercise_id: str,
    permitted: set[str],
    taxonomy: Mapping[str, Mapping[str, Any]],
) -> bool:
    pattern = _pattern(exercise_id, taxonomy)
    return pattern is not None and pattern in permitted


def _candidate_ids(slot: templates.Slot) -> tuple[str, ...]:
    """Ordered collection membership; the slot default grants no permission."""
    return slot.members


def _week_bounds(on_date: str) -> tuple[str, str]:
    day = dt.date.fromisoformat(str(on_date))
    start = day - dt.timedelta(days=day.weekday())
    end = start + dt.timedelta(days=6)
    return start.isoformat(), end.isoformat()


def _plan_mapping(plan_json: str) -> dict[int, str]:
    try:
        plan = json.loads(plan_json)
    except (TypeError, ValueError):
        return {}
    items = plan.get("items") if isinstance(plan, Mapping) else None
    if not isinstance(items, list):
        return {}
    mapping: dict[int, str] = {}
    for index, item in enumerate(items):
        if not isinstance(item, Mapping) or not item.get("exercise_id"):
            continue
        try:
            order = int(item.get("order_index", index))
        except (TypeError, ValueError):
            order = index
        mapping[order] = str(item["exercise_id"])
    return mapping


def _last_choice(history: Sequence[Mapping[int, str]], index: int) -> tuple[str | None, int]:
    """Most recent row containing the slot; newer rows missing that slot are skipped."""
    for start, entry in enumerate(history):
        last = entry.get(index)
        if last is None:
            continue
        count = 0
        for later in history[start:]:
            value = later.get(index)
            if value is None:
                continue
            if value != last:
                break
            count += 1
        return last, count
    return None, 0


def _apply_dwell_exclusion(
    pool: Sequence[str], counts: Mapping[str, int], target: int
) -> tuple[list[str], bool]:
    """Drop candidates at or above the dwell target; keep the pool if all are over.

    The exclusion is the safety net for a lowered target or an edited counter: normal
    completions wrap the counter to 0, so a candidate is not usually at the cap when a
    session is generated. When every candidate is over, the generator still has to produce a
    session, so the pool is returned unchanged and the caller warns.
    """
    kept = [
        exercise_id
        for exercise_id in pool
        if int(counts.get(exercise_id, 0)) < int(target)
    ]
    if kept or not pool:
        return kept, False
    return list(pool), True

AUTO = "auto"
SUGGESTION = "suggestion"
EXCLUDED = "excluded"


def _injury_matches(
    exercise_id: str,
    terms: Iterable[str],
    taxonomy: Mapping[str, Mapping[str, Any]],
) -> bool:
    """Match a concrete exercise id or a pattern:<family> injury identifier."""
    if exercise_id in terms:
        return True
    pattern = _pattern(exercise_id, taxonomy)
    return bool(pattern and f"pattern:{pattern}" in terms)


def _injury_excludes(
    exercise_id: str,
    active_terms: Iterable[str],
    taxonomy: Mapping[str, Mapping[str, Any]],
) -> bool:
    return _injury_matches(exercise_id, active_terms, taxonomy)


def _injury_component(
    injury,
    exercise_id: str,
    taxonomy: Mapping[str, Mapping[str, Any]],
) -> float:
    """Candidate-specific injury score without the per-lift ceiling.

    The injury ceiling already covers every region except the low back, which DEC-INJURY-04
    deliberately leaves to the back-flare rules. The resolver weight is therefore a low-back
    review/monitoring signal only; the active low-back exclusions are hard, not scores. A mild
    flare excludes direct links only, a full flare every linked lift (DEC-INJURY-09).
    """
    region = injury.region("low_back") if injury is not None else None
    if region is None or region.status not in (
        injury_signal.STATUS_REVIEW,
        injury_signal.STATUS_MONITORING,
    ):
        return 1.0
    if not _injury_matches(exercise_id, region.linked_exercises, taxonomy):
        return 1.0
    return 0.65 if region.status == injury_signal.STATUS_REVIEW else 0.85


def _pending_rating(
    exercise_id: str,
    suitability: Mapping[str, Mapping[str, Any]],
    settings: ResolverSettings,
) -> bool:
    """The one rule for a selected-but-unconfirmed exercise.

    When can_do is not required, an unrated exercise is deliberately startable: the athlete
    opted into unrated selection, so it is not a pending confirmation. When can_do is required,
    an unrated suggestion remains pending and blocks the start.
    """
    return (
        suitability.get(exercise_id) is None
        and settings.require_can_do
        and settings.unrated_mode != "exclude"
    )


def _state_reason(state: str) -> str:
    if state == EXCLUDED:
        return "hard-excluded, vetoed, injured or not permitted"
    if state == SUGGESTION:
        return "suggestion-only (unrated/needs confirmation or preference block)"
    return "automatically eligible"


def _candidate_class(
    exercise_id: str,
    permitted: set[str],
    vetoed: set[str],
    active_injury: Set[str],
    suitability: Mapping[str, Mapping[str, Any]],
    settings: ResolverSettings,
    taxonomy: Mapping[str, Mapping[str, Any]],
    registry: pattern_registry.PatternRegistry | None = None,
) -> tuple[str, str]:
    """Classify one candidate and name the first rule that decided it.

    Hard constraints and active injury links always exclude. Unrated behaviour is controlled
    by require_can_do and unrated_mode. will_do=0 and feels_bad=1 are never automatic; the
    corresponding Step 1 flags decide whether they remain suggestion-only or are hidden.
    The reason code is what lets an omitted slot say *why* its pool was empty instead of
    assuming an injury.
    """
    if registry is not None and not registry.exercise_enabled(exercise_id, taxonomy):
        return EXCLUDED, "pattern_disabled"
    if not _pattern_allowed(exercise_id, permitted, taxonomy):
        return EXCLUDED, "pattern_not_permitted"
    if exercise_id in vetoed:
        return EXCLUDED, "constraint_veto"
    if _injury_excludes(exercise_id, active_injury, taxonomy):
        return EXCLUDED, "active_injury"
    rating = suitability.get(exercise_id)
    if rating is None:
        # unrated_mode is the policy for the requirement-on case; when can_do is not
        # required the candidate is admissible automatically.
        if settings.require_can_do:
            if settings.unrated_mode == "confirm":
                return SUGGESTION, "unrated_pending_confirmation"
            return EXCLUDED, "unrated_excluded"
        return AUTO, "eligible"
    flags = suitability_values(rating)
    if not flags["can_do"]:
        return EXCLUDED, "cannot_do"
    if not flags["will_do"]:
        if settings.will_do_blocks:
            return SUGGESTION, "will_do_preference"
        return EXCLUDED, "will_do_preference"
    if flags["feels_bad"]:
        if settings.feels_bad_blocks:
            return SUGGESTION, "feels_bad_preference"
        return EXCLUDED, "feels_bad_preference"
    return AUTO, "eligible"


def _classify_candidates(
    pool: Sequence[str],
    permitted: set[str],
    vetoed: set[str],
    active_injury: Set[str],
    suitability: Mapping[str, Mapping[str, Any]],
    settings: ResolverSettings,
    taxonomy: Mapping[str, Mapping[str, Any]],
    registry: pattern_registry.PatternRegistry | None = None,
) -> tuple[list[str], list[str], dict[str, int]]:
    auto: list[str] = []
    suggestions: list[str] = []
    reasons: dict[str, int] = {}
    for exercise_id in pool:
        state, reason = _candidate_class(
            exercise_id, permitted, vetoed, active_injury, suitability, settings, taxonomy,
            registry,
        )
        reasons[reason] = reasons.get(reason, 0) + 1
        if state == AUTO:
            auto.append(exercise_id)
        elif state == SUGGESTION:
            suggestions.append(exercise_id)
    return auto, suggestions, reasons


#: A candidate exclusion reason maps to the one cause the athlete should read. Hard constraints
#: (a recorded contraindication) and preference/suitability choices are deliberately not folded
#: into `injury`: only an active injury link may produce the injury-modified label.
_OMISSION_CAUSE = {
    "active_injury": "injury",
    "constraint_veto": "constraint",
    "will_do_preference": "preference",
    "feels_bad_preference": "preference",
    "unrated_pending_confirmation": "suitability",
    "unrated_excluded": "suitability",
    "cannot_do": "suitability",
    "pattern_not_permitted": "pattern",
    "pattern_disabled": "pattern_disabled",
}

_OMISSION_REASON = {
    "injury": "an active injury link excludes every otherwise eligible candidate",
    "constraint": "a recorded hard constraint excludes every candidate",
    "preference": "will-do/feels-bad preferences exclude every candidate",
    "suitability": "no candidate is rated can-do (or the unrated policy excludes them)",
    "pattern": "no candidate matches this slot's permitted patterns",
    "pattern_disabled": "every permitted pattern for this slot is disabled",
    "no_candidates": "no exercise is configured for this slot",
    "mixed": "no eligible candidate under the current constraints and preferences",
}


def _omission_diagnostic(
    pool: Sequence[str],
    permitted: set[str],
    vetoed: set[str],
    active_injury: Set[str],
    suitability: Mapping[str, Mapping[str, Any]],
    settings: ResolverSettings,
    taxonomy: Mapping[str, Mapping[str, Any]],
    reasons: Mapping[str, int],
    registry: pattern_registry.PatternRegistry | None = None,
) -> dict[str, Any]:
    """Explain one empty slot without over-attributing it to an active injury.

    Injury is causal only when at least one candidate that the injury excludes would be
    *automatic* with that exclusion removed. A candidate that would still need confirmation
    (unrated with unrated_mode=confirm) or be excluded on suitability does not make the injury
    the cause; its own reason is reported instead. A pool can be empty for hard constraints,
    permitted patterns, ratings or preferences, and those causes keep their own label.
    """
    if not pool:
        return {
            "cause": "no_candidates",
            "reason": _OMISSION_REASON["no_candidates"],
            "excluded": {},
        }
    injury_causal = False
    without_injury: dict[str, int] = {}
    for exercise_id in pool:
        if not _injury_excludes(exercise_id, active_injury, taxonomy):
            continue
        state, reason = _candidate_class(
            exercise_id, permitted, vetoed, set(), suitability, settings, taxonomy,
            registry,
        )
        if state == AUTO:
            injury_causal = True
            break
        if state == SUGGESTION:
            without_injury[reason] = without_injury.get(reason, 0) + 1
    if injury_causal:
        cause = "injury"
    else:
        # The injury codes describe what blocked the pool *with* the injury; they must not
        # outvote the reason the candidates would still be blocked without it.
        codes = {
            code: count
            for code, count in reasons.items()
            if count and code not in {"eligible", "active_injury"}
        }
        for code, count in without_injury.items():
            codes[code] = codes.get(code, 0) + count
        groups = {
            _OMISSION_CAUSE[code] for code in codes if code in _OMISSION_CAUSE
        }
        cause = groups.pop() if len(groups) == 1 else "mixed"
    return {
        "cause": cause,
        "reason": _OMISSION_REASON[cause],
        "excluded": {
            code: count
            for code, count in sorted(reasons.items())
            if count and code != "eligible"
        },
    }


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _stress_component(
    exercise_id: str,
    stress: Mapping[str, recent_stress.StressEntry],
    config: recent_stress.StressConfig,
) -> float:
    entry = stress.get(exercise_id)
    if entry is None:
        return STRESS_MISSING
    return _clamp(1.0 - entry.decayed_sets / max(config.high_decayed_sets, 1.0))


def _session_spinal_extra(
    template: templates.SessionTemplate,
    selected: Mapping[str, str],
    slot: templates.Slot,
    candidate: str,
    week_start: str,
) -> list[tuple[str, str, str, int, None]]:
    """One aggregated extra row per exercise for the proposed generated session.

    spinal_exposures() keys by (session_id, exercise_id). Sending one row per slot would let a
    duplicate exercise overwrite an earlier slot instead of contributing its sets. Aggregate the
    whole proposed session by exercise id before calling the authoritative rule.
    """
    assignment = dict(selected)
    assignment[slot.id] = candidate
    sets_by_exercise: Counter[str] = Counter()
    for current in template.slots:
        exercise_id = assignment.get(current.id) or _default_id(current)
        if exercise_id is not None:
            sets_by_exercise[exercise_id] += int(current.sets)
    session_id = f"generator:{week_start}"
    return [
        (session_id, exercise_id, week_start, sets, None)
        for exercise_id, sets in sets_by_exercise.items()
    ]


def _provisional_spinal_delta(
    rule,
    accounting: RuleContext,
    week_start: str,
    template: templates.SessionTemplate,
    selected: Mapping[str, str],
    slot: templates.Slot,
    candidate: str,
    current_cost: float,
) -> float:
    """Projected whole-session delta from the authoritative spinal rule.

    The proposal includes completed weekly exposures (through accounting), every already
    selected slot, the candidate slot, and the blueprint default for slots not yet selected.
    This keeps candidate comparisons on the same whole-session state while final validation
    remains authoritative.
    """
    if rule is None:
        return 0.0
    extra = _session_spinal_extra(template, selected, slot, candidate, week_start)
    proposed = _weekly_spinal_cost(rule, accounting, week_start, extra)
    return max(0.0, proposed - current_cost)



def _spinal_component(total_cost: float, cap: float) -> float:
    if cap <= 0:
        return 1.0
    return _clamp(1.0 - total_cost / cap)


def _assignment_pattern_sets(
    template: templates.SessionTemplate,
    selected: Mapping[str, str],
    taxonomy: Mapping[str, Mapping[str, Any]],
    keys: Mapping[str, str] | None = None,
) -> Counter[str]:
    totals: Counter[str] = Counter()
    for slot in template.slots:
        # Unchosen choose_one alternatives emit no slot, so their defaults must not
        # count toward required-pattern coverage.
        if template.group_of(slot.id) is not None and slot.id not in selected:
            continue
        exercise_id = selected.get(slot.id) or _default_id(slot)
        if exercise_id is None:
            continue
        key = _pattern_key(exercise_id, taxonomy, keys=keys)
        if key is not None:
            totals[key] += int(slot.sets)
    return totals


def _completed_pattern_sets(
    accounting: RuleContext,
    week_start: str,
    week_end: str,
    taxonomy: Mapping[str, Mapping[str, Any]],
    keys: Mapping[str, str] | None = None,
) -> Counter[str]:
    totals: Counter[str] = Counter()
    frame = accounting.sets
    if frame is None or frame.empty:
        return totals
    required_columns = {"date", "exercise_id", "is_working_set"}
    if not required_columns <= set(frame.columns):
        return totals
    try:
        work = frame[frame["is_working_set"].astype(bool)].copy()
        dates = pd.to_datetime(work["date"], errors="coerce")
        work = work[
            (dates >= pd.Timestamp(week_start))
            & (dates <= pd.Timestamp(week_end))
        ]
    except (TypeError, ValueError):
        return totals
    for exercise_id in work["exercise_id"]:
        key = _pattern_key(str(exercise_id), taxonomy, keys=keys)
        if key is not None:
            totals[key] += 1
    return totals


def _coverage_component(
    completed: Counter[str],
    assigned: Counter[str],
    volume_config: Any,
) -> float:
    targets = getattr(volume_config, "targets", None) or {}
    if not targets:
        return 1.0
    under = 0.0
    over = 0.0
    for key, (low, high) in targets.items():
        total = float(completed.get(key, 0)) + float(assigned.get(key, 0))
        if total < low:
            under += float(low) - total
        elif total > high:
            over += total - float(high)
    denominator = max(
        1.0, sum(max(1.0, float(low)) for low, _high in targets.values())
    )
    raw = 1.0 - (
        REFERENCE_UNDER_TARGET_WEIGHT * under
        + REFERENCE_OVER_TARGET_WEIGHT * over
    ) / denominator
    return _clamp(raw)


def _redundancy_penalty(
    template: templates.SessionTemplate,
    selected: Mapping[str, str],
    slot: templates.Slot,
    candidate: str,
    policy: resolver_policy.ResolverPolicy,
    taxonomy: Mapping[str, Mapping[str, Any]],
) -> float:
    """
    Penalise a candidate that repeats a pattern or muscle emphasis already in the session.

    The penalty is subtracted from the weighted score; it never removes a candidate, so a
    constrained pool still has a usable ranking.
    """
    patterns: Counter[str] = Counter()
    muscles: Counter[str] = Counter()
    for current in template.slots:
        exercise_id = candidate if current.id == slot.id else (
            selected.get(current.id) or _default_id(current)
        )
        if exercise_id is None:
            continue
        pattern = _pattern(exercise_id, taxonomy)
        if pattern:
            patterns[pattern] += 1
        for muscle in taxonomy.get(exercise_id, {}).get("primary_muscles") or ():
            muscles[str(muscle)] += 1
    excess = sum(
        max(0, count - policy.redundancy.max_per_pattern)
        for count in patterns.values()
    )
    excess += sum(
        max(0, count - policy.redundancy.max_per_primary_muscle)
        for count in muscles.values()
    )
    return min(0.5, 0.1 * excess)


def _score(
    exercise_id: str,
    slot: templates.Slot,
    selected: Mapping[str, str],
    template: templates.SessionTemplate,
    accounting: RuleContext,
    injury,
    stress: Mapping[str, recent_stress.StressEntry],
    stress_config: recent_stress.StressConfig,
    suitability: Mapping[str, Mapping[str, Any]],
    dwell_counts: Mapping[str, int],
    settings: ResolverSettings,
    volume_config: Any,
    policy: resolver_policy.ResolverPolicy,
    rule,
    taxonomy: Mapping[str, Mapping[str, Any]],
    current_spinal: float,
    spinal_cap: float,
    last_id: str | None,
    week_start: str,
    week_end: str,
) -> _Candidate:
    """Score one candidate for the standalone generation path.

    Fatigue, spinal, injury and dwell components are normalised by the configured weights;
    coverage nudges toward the week's least-covered patterns and redundancy penalises a second
    lift doing the same work. The returned reasons mirror the arithmetic so the preview can
    explain the choice without re-deriving it.
    """
    stress_value = _stress_component(exercise_id, stress, stress_config)
    candidate_spinal = _provisional_spinal_delta(
        rule, accounting, week_start, template, selected, slot, exercise_id, current_spinal
    )
    spinal = _spinal_component(current_spinal + candidate_spinal, spinal_cap)
    injury_value = _injury_component(injury, exercise_id, taxonomy)
    dwell_count = int(dwell_counts.get(exercise_id, 0))
    dwell_value = dwell_feature.factor(dwell_count, settings.dwell_tau)
    partial = dict(selected)
    partial[slot.id] = exercise_id
    volume_keys = getattr(volume_config, "pattern_volume_keys", None)
    assigned = _assignment_pattern_sets(template, partial, taxonomy, volume_keys)
    completed = _completed_pattern_sets(
        accounting, week_start, week_end, taxonomy, volume_keys
    )
    coverage = _coverage_component(completed, assigned, volume_config)
    redundancy = _redundancy_penalty(template, selected, slot, exercise_id, policy, taxonomy)
    components = (
        ("fatigue", stress_value),
        ("spinal", spinal),
        ("injury", injury_value),
        ("dwell", dwell_value),
    )
    weights = {key: float(REFERENCE_WEIGHTS.get(key, 0.0)) for key, _value in components}
    total_weight = sum(weights.values())
    weighted = (
        sum(weights[key] * value for key, value in components) / total_weight
        if total_weight > 0
        else 0.0
    )
    factor = COVERAGE_FACTORS.get(REFERENCE_COVERAGE_PRIORITY, 0.15)
    score = _clamp(weighted + factor * (coverage - 0.5) - redundancy)
    parts: list[str] = []
    for key, value in components:
        if total_weight <= 0 or weights[key] <= 0:
            continue
        if key == "dwell":
            parts.append(
                f"dwell {value:.2f} (counter {dwell_count} of {settings.dwell_target}, "
                f"weight {weights[key] / total_weight:.2f})"
            )
        else:
            parts.append(
                f"{key} {value:.2f} (weight {weights[key] / total_weight:.2f})"
            )
    reasons = tuple(parts) + (
        f"coverage {coverage:.2f}",
        f"redundancy penalty {redundancy:.2f}",
    )
    return _Candidate(
        exercise_id=exercise_id,
        pattern=_pattern(exercise_id, taxonomy) or "",
        score=score,
        reasons=reasons,
    )


def _rank_key(
    candidate: _Candidate,
    stress: Mapping[str, recent_stress.StressEntry],
) -> tuple:
    """Reference-generator score tie-break; production ordering is seeded dwell.

    The former ``resolver.tie_break`` setting is retired: this test/diagnostic
    path keeps its historical ``least_recent`` tie-break, then canonical id.
    """
    entry = stress.get(candidate.exercise_id)
    last_date = entry.last_date if entry is not None else "0000-00-00"
    return (-candidate.score, last_date, candidate.exercise_id)


def _rank(
    candidates: Sequence[str],
    slot: templates.Slot,
    selected: Mapping[str, str],
    template: templates.SessionTemplate,
    accounting: RuleContext,
    injury,
    stress: Mapping[str, recent_stress.StressEntry],
    stress_config: recent_stress.StressConfig,
    suitability: Mapping[str, Mapping[str, Any]],
    dwell_counts: Mapping[str, int],
    settings: ResolverSettings,
    volume_config: Any,
    policy: resolver_policy.ResolverPolicy,
    rule,
    taxonomy: Mapping[str, Mapping[str, Any]],
    current_spinal: float,
    spinal_cap: float,
    last_id: str | None,
    week_start: str,
    week_end: str,
) -> tuple[_Candidate, ...]:
    """
    Score every candidate for one slot and return them ordered best first.

    Each candidate carries the reasons that produced its score, so the preview can explain the
    choice without re-deriving the components.
    """
    scored = [
        _score(
            exercise_id, slot, selected, template, accounting, injury,
            stress, stress_config, suitability, dwell_counts, settings, volume_config, policy,
            rule, taxonomy, current_spinal, spinal_cap, last_id, week_start, week_end,
        )
        for exercise_id in candidates
    ]
    scored.sort(key=lambda item: _rank_key(item, stress))
    return tuple(scored)


def _alternatives(
    candidates: Sequence[str],
    slot: templates.Slot,
    selected: Mapping[str, str],
    template: templates.SessionTemplate,
    accounting: RuleContext,
    injury,
    stress: Mapping[str, recent_stress.StressEntry],
    stress_config: recent_stress.StressConfig,
    suitability: Mapping[str, Mapping[str, Any]],
    dwell_counts: Mapping[str, int],
    settings: ResolverSettings,
    volume_config: Any,
    policy: resolver_policy.ResolverPolicy,
    rule,
    taxonomy: Mapping[str, Mapping[str, Any]],
    current_spinal: float,
    spinal_cap: float,
    last_id: str | None,
    chosen: str,
    week_start: str,
    week_end: str,
) -> tuple[str, ...]:
    """Return the ranked runners-up after ``chosen`` for the preview payload."""
    if not candidates:
        return ()
    ranked = _rank(
        candidates, slot, selected, template, accounting, injury,
        stress, stress_config, suitability, dwell_counts, settings, volume_config, policy,
        rule, taxonomy, current_spinal, spinal_cap, last_id, week_start, week_end,
    )
    return tuple(item.exercise_id for item in ranked if item.exercise_id != chosen)[:5]


def _repair_candidates(
    slot: templates.Slot,
    pool: Sequence[str],
    permitted,
    vetoed: set[str],
    active_linked: Set[str],
    suitability,
    settings,
    taxonomy,
    dwell_counts,
    missing: set[str],
    registry=None,
) -> list[str]:
    """Return eligible candidates whose pattern covers one of the missing requirements.

    The dwell rule is applied first so the repair respects the same rotation as generation;
    the slot's first canonical collection member is the only non-dwell fallback, and only
    when it is still automatically eligible.
    """
    auto, _slot_suggestions, _exclusions = _classify_candidates(
        pool, permitted, vetoed, active_linked, suitability, settings, taxonomy, registry,
    )
    auto, _fallback = _apply_dwell_exclusion(auto, dwell_counts, settings.dwell_target)
    candidates = [
        exercise_id for exercise_id in auto if _pattern_key(exercise_id, taxonomy, registry) in missing
    ]
    if candidates:
        return candidates
    default_id = _default_id(slot)
    if (
        default_id is not None
        and default_id in pool
        and _candidate_class(
            default_id, permitted, vetoed, active_linked, suitability, settings, taxonomy,
            registry,
        )[0] == AUTO
        and _pattern_key(default_id, taxonomy, registry) in missing
    ):
        return [default_id]
    return []


def _repair_required(
    template: templates.SessionTemplate,
    main_slot: templates.Slot | None,
    pools: Mapping[str, tuple[str, ...]],
    selected: dict[str, str],
    choices: dict[str, _SlotChoice],
    policy: resolver_policy.ResolverPolicy,
    suitability: Mapping[str, Mapping[str, Any]],
    dwell_counts: Mapping[str, int],
    vetoed: set[str],
    active_linked: Set[str],
    taxonomy: Mapping[str, Mapping[str, Any]],
    settings: ResolverSettings,
    accounting: RuleContext,
    injury,
    stress: Mapping[str, recent_stress.StressEntry],
    stress_config: recent_stress.StressConfig,
    volume_config: Any,
    rule,
    current_spinal: float,
    spinal_cap: float,
    session_type: str,
    week_start: str,
    week_end: str,
    registry=None,
    seed: int = PINNED_SEED,
) -> tuple[dict[str, str], dict[str, _SlotChoice], list[str]]:
    """Reassign accessory slots until the policy's required patterns are covered.

    Each pass repairs one uncovered pattern with the best eligible accessory, then re-checks
    the whole assignment. A pattern that cannot be repaired after every slot has been tried
    raises rather than shipping an incomplete session.
    """
    required = {
        volume.volume_target_key(pattern, registry=registry, unregistered="raw")
        for pattern in policy.required_patterns[session_type]
        if registry is None or pattern not in registry.entries
        or registry.is_enabled(pattern)
    }
    warnings: list[str] = []
    for _attempt in range(len(template.slots) * 2 + 1):
        assigned = _assignment_pattern_sets(
            template, selected, taxonomy,
            registry.volume_keys() if registry is not None else None,
        )
        missing = required - set(assigned)
        if not missing:
            return selected, choices, warnings
        changed = False
        for slot in template.slots:
            if _slot_role(slot, main_slot) != "accessory":
                continue
            permitted = _permitted_patterns(
                slot, "accessory", policy, main_slot, taxonomy
            )
            if slot.id not in selected:
                continue
            auto, _slot_suggestions, _exclusions = _classify_candidates(
                pools[slot.id], permitted, vetoed, active_linked, suitability, settings,
                taxonomy, registry,
            )
            auto, _fallback = _apply_dwell_exclusion(
                auto, dwell_counts, settings.dwell_target
            )
            candidates = _repair_candidates(
                slot, pools[slot.id], permitted, vetoed, active_linked, suitability,
                settings, taxonomy, dwell_counts, missing, registry,
            )
            if not candidates:
                continue
            partial = dict(selected)
            partial.pop(slot.id, None)
            ranked = _rank(
                candidates, slot, partial, template, accounting, injury,
                stress, stress_config, suitability, dwell_counts, settings, volume_config,
                policy, rule, taxonomy, current_spinal, spinal_cap, None, week_start, week_end,
            )
            chosen = ranked[0]
            selected[slot.id] = chosen.exercise_id
            choices[slot.id] = _SlotChoice(
                exercise_id=chosen.exercise_id,
                score=chosen.score,
                reasons=("required-pattern repair",) + chosen.reasons,
                alternatives=_alternatives(
                    candidates, slot, partial, template, accounting,
                    injury, stress, stress_config, suitability, dwell_counts, settings,
                    volume_config, policy, rule, taxonomy, current_spinal, spinal_cap, None,
                    chosen.exercise_id, week_start, week_end,
                ),
                pending_rating=_pending_rating(
                    chosen.exercise_id, suitability, settings
                ),
            )
            warnings.append(
                f"{slot.id}: required-pattern repair selected {chosen.exercise_id}"
            )
            changed = True
            break
        if not changed:
            raise GenerationError(
                f"{session_type}: required patterns not covered: {sorted(missing)}",
                session_type=session_type,
            )
    raise GenerationError(
        f"{session_type}: required-pattern repair did not settle",
        session_type=session_type,
    )


def _spinal_rule(rule_document: str):
    """The weekly spinal-cost rule, parsed from the gathered rules text."""
    return rules_loader.load_document_text(rule_document).rule("PRG-SPINE-001")


def _weekly_spinal_cost(
    rule,
    accounting: RuleContext,
    week_start: str,
    extra: Sequence[tuple] = (),
) -> float:
    if rule is None:
        return 0.0
    costs = rules_registry.weekly_spinal_costs(rule, accounting, extra)
    return float(costs.get(rules_registry.iso_week(week_start), {}).get("cost", 0.0))


def _spinal_cap(context: RuleContext, rule) -> float:
    if context.spinal_cap is not None:
        return float(context.spinal_cap)
    return float(rules_registry.spinal_params(rule)["cap"])


def _validate_spinal(
    rule,
    accounting: RuleContext,
    template: templates.SessionTemplate,
    selected: Mapping[str, str],
    for_date: str,
    cap: float,
    session_type: str,
) -> None:
    if rule is None:
        return
    sets_by_exercise: Counter[str] = Counter()
    for slot in template.slots:
        if slot.id in selected:
            sets_by_exercise[selected[slot.id]] += int(slot.sets)
    extras = [
        (f"generator:{for_date}", exercise_id, for_date, sets, None)
        for exercise_id, sets in sets_by_exercise.items()
    ]
    week = rules_registry.iso_week(for_date)
    costs = rules_registry.weekly_spinal_costs(rule, accounting, extras)
    total = float(costs.get(week, {}).get("cost", 0.0))
    if total > cap + 1e-9:
        raise GenerationError(
            f"{session_type}: projected weekly spinal cost {total:.2f} exceeds cap {cap:.2f}",
            session_type=session_type,
        )

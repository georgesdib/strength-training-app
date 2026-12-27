"""Read-only evaluation of one complete, validated exercise assignment.

Step 4 uses the existing prescription pipeline once per complete assignment. This module is the
contract for that evaluation: it accepts exactly one eligible exercise for every slot, builds a
generated template, runs the normal engine read-only, and returns deterministic post-budget
components. It does not search assignments, choose a winner, persist anything, or wire the
generator into the engine.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from strength_coach.features import injury_preference, injury_signal
from strength_coach.prescribe import (
    build_prescription,
    role_quality,
    selection_tax,
    templates,
)
from strength_coach.prescribe.models import Prescription

if TYPE_CHECKING:  # pragma: no cover - import cycle guard, annotations only
    from strength_coach.rules import History

# Heuristic ordering weights, not calibrated utility. Hard feasibility is separate in
# AssignmentEvaluation.feasible; these terms only rank otherwise valid candidates.
# Unknown loads intentionally also incur the non-executable penalty because an unknown load is
# a cause of non-executability; the two reasons are kept visible in the diagnostic list.
ISSUE_PENALTY = 10.0
NON_EXECUTABLE_PENALTY = 2.0
SPINAL_OVER_PENALTY = 3.0
TIME_OVER_PENALTY = 1.0
# Soft policy weight for an active-region load. It orders otherwise valid assignments; it is
# not a utility and never changes feasibility. Calibrated so a level-1 back flare can prefer a
# low-axial squat without overriding volume or time.
INJURY_LOAD_WEIGHT = 2.0
VOLUME_ERROR_WEIGHT = 2.0
WARNING_PENALTY = 0.05
SESSION_REPLACED_PENALTY = 5.0
STRUCTURAL_PENALTY = 10.0


@dataclass(frozen=True)
class EvaluationInputs:
    """All build inputs shared by the evaluator and the eventual final build.

    The caller supplies conn, for_date, session_type and template; they are deliberately not
    part of this immutable contract. Keeping one object for the remaining arguments prevents
    the evaluator and production build from drifting apart. Selection fields exist only for
    signature parity; validate_for_resolver rejects them because resolver evaluation must not
    replace the assigned exercises.
    """

    document: Any = None
    thresholds: Any = None
    undulation: Any = None
    history: Any = None
    vbt: Any = None
    # The gathered configuration and its resolved settings. Carrying them means one resolver
    # build reads the config directory once, not once per candidate evaluation.
    config: Any = None
    features: Any = None
    budget: Any = None
    #: The gathered dated block, so the evaluator's final build uses the same view/derived
    #: data the resolver already holds instead of re-gathering from a connection.
    derived: Any = None
    # The outermost caller's calibration sink. `evaluate_assignment` uses its own local sink
    # and returns those targets, so candidate evaluations never touch this one.
    pending: Any = None
    # One rule evaluation for the builds that share this context (the resolver's finalists).
    # None means the build evaluates its own rule document.
    policy_result: Any = None
    apply_selection: bool = False
    selection_confirmed: bool = False
    minimum_session: bool = False
    minimum_target_minutes: int | None = None
    minimum_include_main: bool = False
    minimum_accessories_only: bool = False
    resolver_policy: Any = None
    technique_throttle: bool = False
    technique_throttle_pattern: str | Sequence[str] | None = None
    deload_decision: Any = None
    # Suggestion-only deload (issue #96 PR A): carried for signature
    # parity; candidate evaluations leave it unset so the warning
    # cannot move scores, and the final build records it once.
    deload_suggestion: Any = None
    deload_diagnostics: Any = None
    drop_confirmed: bool = False
    top_set_intent: str | None = None
    projected_items: tuple[Mapping[str, Any], ...] = ()
    projected_sessions: int = 0

    def validate_for_resolver(self) -> None:
        """Reject inputs that could replace the assigned exercise selection."""
        if self.apply_selection or self.selection_confirmed:
            raise ValueError(
                "resolver evaluation cannot apply selection; "
                "apply_selection/selection_confirmed must be off"
            )

    def as_build_kwargs(self) -> dict[str, Any]:
        """Arguments accepted by build_prescription, excluding conn/date/type/template."""
        return {
            "document": self.document,
            "thresholds": self.thresholds,
            "undulation": self.undulation,
            "history": self.history,
            "vbt": self.vbt,
            "config": self.config,
            "features": self.features,
            "budget": self.budget,
            "pending": self.pending,
            "policy_result": self.policy_result,
            "apply_selection": self.apply_selection,
            "selection_confirmed": self.selection_confirmed,
            "minimum_session": self.minimum_session,
            "minimum_target_minutes": self.minimum_target_minutes,
            "minimum_include_main": self.minimum_include_main,
            "minimum_accessories_only": self.minimum_accessories_only,
            "technique_throttle": self.technique_throttle,
            "technique_throttle_pattern": self.technique_throttle_pattern,
            "deload_decision": self.deload_decision,
            "deload_suggestion": self.deload_suggestion,
            "deload_diagnostics": self.deload_diagnostics,
            "drop_confirmed": self.drop_confirmed,
            "top_set_intent": self.top_set_intent,
            "projected_items": self.projected_items,
            "projected_sessions": self.projected_sessions,
        }


@dataclass(frozen=True)
class EvaluationComponents:
    """Deterministic post-pipeline terms used by the assignment score."""

    executable: bool
    issues: int
    unknown_loads: int
    volume_error: float
    spinal_over_cap: bool
    # Diagnostic only; headroom does not contribute to score or feasibility.
    spinal_headroom: float
    time_over_planned: bool
    time_over_minutes: float
    warnings: int
    # Soft injury preference: highest active-region load (0-1) and its region. Zero means no
    # active mapped region, not "safe".
    injury_load: float = 0.0
    injury_region: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "executable": self.executable,
            "issues": self.issues,
            "unknown_loads": self.unknown_loads,
            "volume_error": round(self.volume_error, 4),
            "spinal_over_cap": self.spinal_over_cap,
            "spinal_headroom": round(self.spinal_headroom, 4),
            "time_over_planned": self.time_over_planned,
            "time_over_minutes": round(self.time_over_minutes, 4),
            "warnings": self.warnings,
            "injury_load": round(self.injury_load, 6),
            "injury_region": self.injury_region,
        }


@dataclass(frozen=True)
class AssignmentEvaluation:
    """One complete assignment and the pipeline outcome it produced."""

    assignment: tuple[tuple[str, str], ...]
    score: float
    components: EvaluationComponents
    prescription: Prescription
    reasons: tuple[str, ...]
    assignment_preserved: bool = True
    session_replaced: bool = False
    replacement_reason: str | None = None
    structural_violations: tuple[str, ...] = ()
    quality: role_quality.RoleQualitySnapshot | None = None
    # Calibration targets this evaluation produced. The resolver merges them after the search;
    # candidate builds never append to a shared sink.
    calibration_targets: tuple[Any, ...] = ()

    @property
    def quality_key(self) -> tuple:
        """Lexicographic hierarchy: band gate, intent, role classes, volume, recovery, score."""
        vector = self.quality.vector if self.quality is not None else ()
        return (
            *vector,
            round(self.components.volume_error, 6),
            round(self.components.time_over_minutes, 3),
            round(self.components.injury_load, 6),
            self.components.warnings,
            round(self.score, 6),
            self.assignment,
        )

    @property
    def classic_score_key(self) -> tuple:
        """The pre-WP6 additive key, retained only for the fixed-history comparison."""
        return (round(self.score, 6), self.assignment)

    @property
    def feasible(self) -> bool:
        """Hard feasibility only: executable, no issues, spinal cap, exact assignment and
        distinct-slot required-pattern coverage.

        Time overruns, volume-target error and warnings are soft objectives, not feasibility.
        """
        return (
            self.components.executable
            and self.components.issues == 0
            and not self.components.spinal_over_cap
            and self.assignment_preserved
            and not self.session_replaced
            and not self.structural_violations
        )

    @property
    def infeasibility_reason(self) -> str | None:
        if self.session_replaced:
            return self.replacement_reason or "session/template was replaced"
        if not self.assignment_preserved:
            return "prescription exercises differ from the assignment"
        if self.structural_violations:
            return self.structural_violations[0]
        if not self.components.executable:
            return "prescription is not executable"
        if self.components.issues:
            return f"{self.components.issues} validation/constraint issue(s)"
        if self.components.spinal_over_cap:
            return "weekly spinal cap exceeded"
        return None

    def as_dict(self) -> dict[str, Any]:
        return {
            "assignment": dict(self.assignment),
            "score": round(self.score, 4),
            "feasible": self.feasible,
            "infeasibility_reason": self.infeasibility_reason,
            "reasons": list(self.reasons),
            "components": self.components.as_dict(),
            "issues": list(self.prescription.issues),
            "unknown_loads": [
                item.exercise_id
                for item in self.prescription.items
                if item.unknown_load_reason is not None
            ],
            "assignment_preserved": self.assignment_preserved,
            "session_replaced": self.session_replaced,
            "replacement_reason": self.replacement_reason,
            "structural_violations": list(self.structural_violations),
            "quality": self.quality.as_dict() if self.quality is not None else None,
            "quality_key": [
                *self.quality_key[:-1],
                [list(pair) for pair in self.assignment],
            ],
            "classic_score_key": [
                round(self.score, 6),
                [list(pair) for pair in self.assignment],
            ],
            "warnings": list(self.prescription.warnings),
        }


def candidate_ids(pool: Sequence[str] | None, *, where: str) -> tuple[str, ...]:
    """Strictly validate a candidate pool; never coerce or hide malformed ids."""
    if pool is None or isinstance(pool, str) or not isinstance(pool, Sequence):
        raise ValueError(f"{where}: candidate pool must be a sequence of exercise ids")
    ordered: list[str] = []
    seen: set[str] = set()
    for value in pool:
        if not isinstance(value, str):
            raise ValueError(
                f"{where}: candidate id must be a string, got {type(value).__name__}"
            )
        if not value.strip():
            raise ValueError(f"{where}: candidate id must be a non-empty string")
        if value in seen:
            raise ValueError(f"{where}: duplicate candidate id {value!r}")
        seen.add(value)
        ordered.append(value)
    if not ordered:
        raise ValueError(f"{where}: candidate pool is empty")
    return tuple(ordered)


def validate_assignment(
    base: templates.SessionTemplate,
    assignment: Mapping[str, str],
    candidate_pools: Mapping[str, Sequence[str]],
) -> tuple[tuple[str, str], ...]:
    """Return the assignment in template slot order or raise a field-level error.

    Exact coverage is required: one non-empty exercise per slot, no missing or unknown slots,
    and every selection must appear in that slot's explicit eligible pool. Blueprint defaults
    are never substituted here.
    """
    grouped = {slot for _g, alts in base.choose_one for slot in alts}
    expected = tuple(slot.id for slot in base.slots if slot.id not in grouped)
    expected_set = set(expected)
    assignment_keys = set(assignment)
    missing = sorted(expected_set - assignment_keys)
    unknown = sorted(assignment_keys - {slot.id for slot in base.slots})
    group_errors = []
    for group, alternatives in base.choose_one:
        chosen = [slot for slot in alternatives if slot in assignment_keys]
        if len(chosen) != 1:
            group_errors.append(f"{group}: chose {chosen}")
    if missing or unknown or group_errors:
        raise ValueError(
            "assignment must cover every slot exactly (one alternative per "
            f"choose_one group); missing {missing}, unknown {unknown}, "
            f"groups {group_errors}"
        )

    pool_keys = set(candidate_pools)
    all_slots = {slot.id for slot in base.slots}
    missing_pools = sorted(assignment_keys - pool_keys)
    unknown_pools = sorted(pool_keys - all_slots)
    if missing_pools or unknown_pools:
        raise ValueError(
            "candidate pools must cover every assigned slot; "
            f"missing {missing_pools}, unknown {unknown_pools}"
        )

    validated: list[tuple[str, str]] = []
    for slot in base.slots:
        if slot.id not in assignment:
            continue
        exercise_id = assignment[slot.id]
        if not isinstance(exercise_id, str) or not exercise_id.strip():
            raise ValueError(f"slot {slot.id!r}: exercise id must be a non-empty string")
        pool = candidate_ids(
            candidate_pools[slot.id], where=f"slot {slot.id!r}"
        )
        if exercise_id not in pool:
            raise ValueError(
                f"slot {slot.id!r}: {exercise_id!r} is not in the eligible candidate pool"
            )
        validated.append((slot.id, exercise_id))
    return tuple(validated)


def assignment_template(
    base: templates.SessionTemplate,
    assignment: Mapping[str, str],
    candidate_pools: Mapping[str, Sequence[str]],
) -> templates.SessionTemplate:
    """Return a concrete generated template from a complete validated assignment."""
    validated = validate_assignment(base, assignment, candidate_pools)
    selected = dict(validated)
    main = next(
        (
            slot
            for slot in base.slots
            if base.primary_exercise in slot.exercises
        ),
        None,
    )
    return replace(
        base,
        slots=tuple(
            replace(slot, exercise=selected[slot.id], variants=())
            for slot in base.slots if slot.id in selected
        ),
        choose_one=(),
        primary_exercise=(
            selected.get(main.id, base.primary_exercise) if main is not None else base.primary_exercise
        ),
    )


def _volume_error(prescription: Prescription) -> float:
    panel = prescription.notes.get("volume_panel") or {}
    groups = panel.get("groups") or {}
    error = 0.0
    total = 0.0
    for group in groups.values():
        target = float(group.get("target") or 0.0)
        if target <= 0:
            continue
        after = float(group.get("after") or 0.0)
        error += abs(after - target)
        total += target
    return error / total if total > 0 else 0.0


def _components(
    prescription: Prescription,
    *,
    injury_load: float = 0.0,
    injury_region: str | None = None,
) -> EvaluationComponents:
    spinal = prescription.notes.get("spinal_cap") or {}
    time = prescription.notes.get("session_time") or {}
    estimated = time.get("estimated_minutes")
    planned = time.get("planned_minutes")
    over_minutes = 0.0
    if estimated is not None and planned is not None:
        over_minutes = max(0.0, float(estimated) - float(planned))
    return EvaluationComponents(
        executable=bool(prescription.executable),
        issues=len(prescription.issues),
        unknown_loads=sum(
            1 for item in prescription.items if item.unknown_load_reason is not None
        ),
        volume_error=_volume_error(prescription),
        spinal_over_cap=bool(spinal.get("over_cap")),
        spinal_headroom=float(spinal.get("headroom") or 0.0),
        time_over_planned=bool(time.get("over_planned")) or over_minutes > 0,
        time_over_minutes=over_minutes,
        warnings=len(prescription.warnings),
        injury_load=injury_load,
        injury_region=injury_region,
    )


def score_components(components: EvaluationComponents) -> tuple[float, tuple[str, ...]]:
    """Lower is better; return heuristic score and transparent reason strings.

    An unknown load is also non-executable, so it intentionally receives both the generic
    executable penalty and the unknown-load penalty. These weights order candidates; they are not
    calibrated utilities, and soft terms do not change AssignmentEvaluation.feasible.
    """
    score = 0.0
    reasons: list[str] = []
    if components.issues:
        score += ISSUE_PENALTY * components.issues
        reasons.append(f"{components.issues} validation issue(s)")
    if not components.executable:
        score += NON_EXECUTABLE_PENALTY
        reasons.append("not executable")
    if components.unknown_loads:
        penalty = NON_EXECUTABLE_PENALTY * components.unknown_loads
        score += penalty
        reasons.append(f"{components.unknown_loads} unknown load(s)")
    if components.spinal_over_cap:
        score += SPINAL_OVER_PENALTY
        reasons.append("weekly spinal cap exceeded")
    if components.time_over_planned:
        penalty = TIME_OVER_PENALTY + components.time_over_minutes / 30.0
        score += penalty
        reasons.append("session time over the planned target")
    score += VOLUME_ERROR_WEIGHT * components.volume_error
    if components.volume_error:
        reasons.append(f"volume target error {components.volume_error:.2f}")
    if components.warnings:
        score += WARNING_PENALTY * components.warnings
        reasons.append(f"{components.warnings} warning(s)")
    if components.injury_load:
        score += INJURY_LOAD_WEIGHT * components.injury_load
        region = components.injury_region or "active"
        reasons.append(
            f"{region} load {components.injury_load:.2f} while the region is active"
        )
    return round(score, 6), tuple(reasons)


def _safety_top_set(
    prescription: Prescription,
    injury_load: injury_preference.InjuryLoad,
    *,
    eligible_lifts: Sequence[str],
    primary_exercise: str | None,
) -> tuple[Prescription, str | None]:
    """Waive an unsatisfied top set when the safety preference kept the safer lift.

    Only the ``outside_policy`` outcome is rewritten: a top set blocked for a missing load or a
    design reason keeps its real status. The rewrite is additive on the wire (a reason code).
    """
    if not injury_load.active:
        return prescription, None
    if primary_exercise is not None and primary_exercise in eligible_lifts:
        return prescription, None
    top_set = prescription.notes.get("top_set") or {}
    if (
        top_set.get("status") != "unsatisfied"
        or top_set.get("reason_code") != "outside_policy"
    ):
        return prescription, None
    notes = dict(prescription.notes)
    notes["top_set"] = {
        **top_set,
        "status": "fallback",
        "reason_code": "safety_override",
        "reason": (
            f"active {injury_load.region} injury preference: the lower-load lift is not "
            "top-set eligible, so the top set is waived"
        ),
    }
    return replace(prescription, notes=notes), injury_load.region


def _connection(store):
    """The connection behind a store view, a plain connection, or nothing."""
    if store is None:
        return None
    return getattr(store, "conn", store)


def evaluate_assignment(
    store,
    *,
    for_date: str,
    base_template: templates.SessionTemplate,
    assignment: Mapping[str, str],
    candidate_pools: Mapping[str, Sequence[str]],
    inputs: EvaluationInputs | None = None,
    history: History | None = None,
    injury_preference_enabled: bool = True,
) -> AssignmentEvaluation:
    """Run one complete, validated assignment through the real engine read-only.

    The normal build applies readiness, continuity, deload, spinal, volume, time and validation.
    No engine function in this path writes to the store; the caller may use the returned
    prescription for preview/selection but must not persist it from the evaluator.

    `history` lets a caller that evaluates several assignments from the same past (the resolver
    beam) load the enriched frame once; it is passed to the engine beside `inputs` rather than
    inside it, so the prescription input fingerprint keeps describing the request, not the
    history snapshot.

    `store` is the read seam the build uses. A plain connection is still accepted for callers
    that hold one, and `None` lets a caller that only needs the structural checks (a beam unit
    test with a fake evaluator) pass nothing.
    """
    conn = _connection(store)
    validated = validate_assignment(base_template, assignment, candidate_pools)
    build_inputs = inputs or EvaluationInputs()
    build_inputs.validate_for_resolver()
    template = assignment_template(base_template, assignment, candidate_pools)
    from strength_coach.prescribe import generator, resolver_policy
    from strength_coach.utils import exercises, pattern_registry

    # `store` may be a connection in unit tests that only need the structural checks; only a
    # real view carries the build's taxonomy.
    store_taxonomy = getattr(store, "taxonomy", None)
    store_demands = getattr(store, "demands", None)
    policy = build_inputs.resolver_policy or (
        resolver_policy.ResolverPolicy.from_text(
            build_inputs.config.resolver_policy,
            entities=(
                store_taxonomy.entities if store_taxonomy is not None else None
            ),
            templates_body=build_inputs.config.session_types,
            catalogue_document=build_inputs.config.variants,
            patterns_document=build_inputs.config.patterns,
        )
        if build_inputs.config is not None else resolver_policy.ResolverPolicy.load()
    )
    taxonomy_entities = (
        store_taxonomy.entities
        if store_taxonomy is not None
        else exercises.taxonomy().entities
    )
    structural_violations = generator.required_pattern_violations(
        template,
        dict(validated),
        policy,
        taxonomy_entities,
        pattern_registry.registry_from_config(
            build_inputs.config.patterns if build_inputs.config is not None else None,
            entities=taxonomy_entities,
        ),
    )
    build_kwargs = {
        key: value
        for key, value in build_inputs.as_build_kwargs().items()
        if key not in {"config", "features", "budget"}
    }
    calibration_targets: list[Any] = []
    build_kwargs["pending"] = calibration_targets
    if history is not None:
        build_kwargs["history"] = history
    if build_inputs.derived is not None and getattr(store, "config", None) is not None:
        from strength_coach.prescribe import engine

        prescription = engine.build_from_view(
            store,
            derived=build_inputs.derived,
            for_date=for_date,
            session_type=base_template.session_type,
            template=template,
            use_resolver=False,
            apply_drop=False,
            **build_kwargs,
        )
    else:
        prescription = build_prescription(
            conn,
            for_date=for_date,
            session_type=base_template.session_type,
            template=template,
            use_resolver=False,
            # The resolver evaluates one assignment against its own template. The drop branch
            # is a week-level decision taken before dispatch; applying it here would rename the
            # session and make the candidate infeasible.
            apply_drop=False,
            **build_kwargs,
        )
    injury_preference_config = None
    if (
        build_inputs.config is not None
        and build_inputs.config.injury_preference is not None
    ):
        injuries_config = (
            injury_signal.InjuryConfig.from_document(
                build_inputs.config.injuries, taxonomy=store_taxonomy
            )
            if build_inputs.config.injuries is not None
            else None
        )
        injury_preference_config = (
            injury_preference.InjuryPreferenceConfig.from_document(
                build_inputs.config.injury_preference, injuries=injuries_config
            )
        )
    injury_load = (
        injury_preference.regional_load(
            prescription, config=injury_preference_config
        )
        if injury_preference_enabled
        else injury_preference.InjuryLoad(0.0, None, {})
    )
    components = _components(
        prescription,
        injury_load=injury_load.load,
        injury_region=injury_load.region,
    )
    score, reasons = score_components(components)
    safety_region = None
    if injury_preference_enabled and injury_load.active:
        prescription, safety_region = _safety_top_set(
            prescription,
            injury_load,
            eligible_lifts=policy.top_set.eligible_lifts,
            primary_exercise=template.primary_exercise,
        )
        if safety_region is not None:
            reasons += (
                f"top set waived to spare the active {safety_region} region",
            )
    actual = tuple(item.exercise_id for item in prescription.items)
    expected = tuple(exercise_id for _slot_id, exercise_id in validated)
    assignment_preserved = actual == expected
    session_replaced = prescription.session_type != base_template.session_type
    replacement_reason = None
    if session_replaced:
        replacement_reason = (
            f"prescription session type {prescription.session_type!r} replaced "
            f"template {base_template.session_type!r}"
        )
        score += SESSION_REPLACED_PENALTY
        reasons += ("session/template was replaced",)
    elif not assignment_preserved:
        replacement_reason = (
            "prescription exercise list differs from the validated assignment "
            "(constraint omission or template substitution)"
        )
        score += SESSION_REPLACED_PENALTY
        reasons += ("assignment exercises were not preserved",)
    if structural_violations:
        score += STRUCTURAL_PENALTY
        reasons += structural_violations
    panel = prescription.notes.get("volume_panel") or {}
    band = panel.get("band") or {}
    after = float(panel.get("after") or 0.0)
    band_penalty = 0
    if band:
        low = float(band.get("low") or 0.0)
        high = float(band.get("high") or 0.0)
        if after < low or after > high:
            band_penalty = 1
    top_set = prescription.notes.get("top_set") or {}
    intent_penalty = (
        0
        if safety_region is not None
        else (1 if top_set.get("status") == "unsatisfied" else 0)
    )
    quality = None
    # A document build has no connection, but its derived block carries the same two reads
    # the adapter's snapshot makes: the suitability ratings and the performed-slot history.
    # Passing them keeps role-quality ranking (and its previous-choice exposure) on the replay
    # path instead of silently dropping it. An adapter build leaves both unset and keeps the
    # unchanged connection path.
    derived = build_inputs.derived
    document_ranked = (
        conn is None
        and derived is not None
        and hasattr(derived, "suitability")
        and hasattr(derived, "previous_choices")
    )
    if (
        (conn is not None or document_ranked)
        and prescription.items
        and assignment_preserved
        and not session_replaced
    ):
        quality = role_quality.snapshot(
            conn=conn,
            for_date=for_date,
            base=base_template,
            assignment=dict(validated),
            prescription=prescription,
            band_penalty=band_penalty,
            intent_penalty=intent_penalty,
            # The build's own documents, when it gathered a bundle: the quality read then
            # never re-reads the config directory or the process taxonomy singleton.
            config=(
                role_quality.RoleQualityConfig.from_document(
                    build_inputs.config.role_quality
                )
                if build_inputs.config is not None
                else None
            ),
            tax_config=(
                selection_tax.TaxConfig.from_document(
                    build_inputs.config.selection_tax
                )
                if build_inputs.config is not None
                else None
            ),
            entities=(
                store_taxonomy.entities if store_taxonomy is not None else None
            ),
            demands=store_demands,
            suitability=derived.suitability if document_ranked and derived is not None else None,
            previous=derived.previous_choices if document_ranked and derived is not None else None,
            # The carried map is keyed by configured-template position, while `base_template`
            # is the resolver's shaped template. The gathered slot ids let the snapshot remap
            # by identity, so pruning cannot move a performed choice onto a neighbour.
            previous_slot_ids=(
                derived.template_slot_ids if document_ranked and derived is not None else None
            ),
        )
    return AssignmentEvaluation(
        assignment=validated,
        score=round(score, 6),
        components=components,
        prescription=prescription,
        reasons=reasons,
        assignment_preserved=assignment_preserved,
        session_replaced=session_replaced,
        replacement_reason=replacement_reason,
        structural_violations=structural_violations,
        quality=quality,
        calibration_targets=tuple(calibration_targets),
    )

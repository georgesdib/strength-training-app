"""Step 4C resolver wiring: candidate pools -> bounded beam -> final prescription.

The generator supplies eligible pools, the beam searches complete assignments, and the real
evaluator builds each final candidate through the normal prescription pipeline once. The winning
prescription is the final build; it is not rebuilt. This module does not persist anything and does
not own scheduler/UI concerns.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any

from strength_coach.features import volume as volume_feature
from strength_coach.prescribe import beam as beam_mod
from strength_coach.prescribe import generated as generated_snapshot
from strength_coach.prescribe import (
    generator,
    minimum_session,
    resolver_policy,
    role_quality,
    templates,
)
from strength_coach.prescribe.canonical import canonical, content_digest, dtype_info
from strength_coach.prescribe.errors import RESOLVER_STAGE_CODES
from strength_coach.prescribe.evaluator import EvaluationInputs, evaluate_assignment
from strength_coach.prescribe.models import Prescription
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.prescribe.seed import SeedError, resolve_seed, validate_seed
from strength_coach.prescribe.store_view import DocumentView, StoreView
from strength_coach.rules import History
from strength_coach.utils import exercises

PRESCRIPTION_INPUT_FINGERPRINT_VERSION = "prescription-input-v8"


class _PrescriptionEvaluationError(Exception):
    def __init__(self, cause: Exception) -> None:
        self.cause = cause
        super().__init__(str(cause))


def _minimum_required_patterns(
    required: Mapping[str, tuple[str, ...]],
    session_type: str,
    retained_ids: set[str],
    omitted_ids: set[str],
    candidate_patterns: Mapping[str, Mapping[str, str | None]],
    registry=None,
    blueprint_patterns: set[str] | None = None,
) -> tuple[list[str], list[str], set[str], set[str]]:
    """Filter required patterns using actual eligible candidate patterns, not slot defaults."""
    retained_patterns: set[str] = set()
    omitted_patterns: set[str] = set()
    for slot_id, patterns in candidate_patterns.items():
        bucket = retained_patterns if slot_id in retained_ids else omitted_patterns
        bucket.update(pattern for pattern in patterns.values() if pattern)
    # Compare on the volume-ledger key, not the raw taxonomy pattern: aliases such as
    # core_anti_extension -> core and squat_unilateral -> squat would otherwise look missing
    # even when an omitted slot carried them.
    retained_keys = {
        volume_feature.volume_target_key(p, registry=registry, unregistered="raw")
        for p in retained_patterns
    }
    omitted_keys = {
        volume_feature.volume_target_key(p, registry=registry, unregistered="raw")
        for p in omitted_patterns
    }
    kept: list[str] = []
    dropped: list[str] = []
    for pattern in required.get(session_type, ()):
        key = volume_feature.volume_target_key(
            pattern, registry=registry, unregistered="raw"
        )
        if key in retained_keys:
            kept.append(pattern)
        elif key in omitted_keys or (
            blueprint_patterns is not None
            and key in {
                volume_feature.volume_target_key(
                    p, registry=registry, unregistered="raw"
                )
                for p in blueprint_patterns
            }
        ):
            # Dropped, not an integrity error: a retained multi-pattern
            # collection slot can survive on another pattern while every
            # candidate covering this requirement is ineligible (for
            # example the knee-flexion collection can survive on a
            # hamstring-eccentric candidate when the knee-flexion
            # candidates are blocked). The caller records the pattern in
            # omitted_required_patterns, so the degraded shape is never
            # silent.
            dropped.append(pattern)
        else:
            raise ResolverBuildError(
                "final_integrity",
                f"minimum-session shape cannot cover required pattern {pattern!r}",
            )
    return kept, dropped, retained_patterns, omitted_patterns


_UNKNOWN_OMISSION = {
    "cause": "mixed",
    "reason": "no eligible candidate under the current constraints and preferences",
    "excluded": {},
}


def _modification_payload(
    omitted_slots: list[dict[str, Any]],
    omitted_required_patterns: list[str],
) -> dict[str, Any]:
    """Shape the applied-omission note and choose its label from the actual causes.

    `injury_modified` is reserved for an omission an active injury link caused. Any other
    empty pool is a neutral modified session, even though the fallback mechanism is shared.
    The per-slot cause and reason stay in `omitted_slots` either way.
    """
    causes = {str(item.get("cause") or "mixed") for item in omitted_slots}
    injury = "injury" in causes
    cause = "injury" if injury else (causes.pop() if len(causes) == 1 else "mixed")
    return {
        "applied": True,
        "label": "Injury-modified session" if injury else "Modified session",
        "cause": cause,
        "omitted_slots": omitted_slots,
        "omitted_required_patterns": omitted_required_patterns,
    }


def _prune_empty_slots(
    pools: generator.CandidatePools,
    template: templates.SessionTemplate,
    policy: resolver_policy.ResolverPolicy,
    session_type: str,
) -> tuple[templates.SessionTemplate, resolver_policy.ResolverPolicy, dict[str, Any]] | None:
    """Drop slots with no eligible candidate (never the main) and relax their patterns.

    This is the injury-modified fallback: the athlete keeps the main lift and every safe slot.
    It is recorded in the prescription note so the omission is never silent.
    """
    main_slot = pools.main_slot
    main_id = main_slot.id if main_slot is not None else None
    kept: list[templates.Slot] = []
    omitted: list[templates.Slot] = []
    for slot in template.slots:
        if not (pools.pools.get(slot.id) or ()) and slot.id != main_id:
            omitted.append(slot)
            continue
        kept.append(slot)
    if not omitted:
        return None
    taxonomy = exercises.taxonomy().entities
    patterns_view = {
        slot_id: dict(patterns)
        for slot_id, patterns in pools.candidate_patterns.items()
    }
    for slot in omitted:
        bucket = patterns_view.setdefault(slot.id, {})
        for exercise_id in slot.members:
            pattern = (taxonomy.get(exercise_id) or {}).get("pattern")
            if pattern:
                bucket[exercise_id] = pattern
    retained_ids = {slot.id for slot in kept}
    omitted_ids = {slot.id for slot in pools.template.slots} - retained_ids
    kept_patterns, dropped, _retained, _omitted = _minimum_required_patterns(
        dict(policy.required_patterns), session_type, retained_ids, omitted_ids,
        patterns_view, pools.pattern_registry,
        blueprint_patterns={
            str(pattern)
            for slot in pools.template.slots
            for exercise_id in slot.members
            if (pattern := (taxonomy.get(exercise_id) or {}).get("pattern"))
        },
    )
    new_policy = replace(
        policy,
        required_patterns=MappingProxyType({
            **policy.required_patterns,
            session_type: tuple(kept_patterns),
        }),
    )
    omitted_slots = [
        {
            "slot": slot.id,
            **(dict(pools.omission.get(slot.id) or {}) or _UNKNOWN_OMISSION),
        }
        for slot in omitted
    ]
    note = _modification_payload(omitted_slots, sorted(dropped))
    return template.pruned({slot.id for slot in kept}), new_policy, note


def _relax_required_patterns(
    policy: resolver_policy.ResolverPolicy,
    session_type: str,
    omitted: Sequence[str],
) -> resolver_policy.ResolverPolicy:
    """Remove relaxed required patterns from the policy the beam and validity check use.

    `omitted` is the raw-name tuple from `CandidatePools`; the pool builder already made
    the decision, so this only keeps the policy passed to the evaluator and final
    validation on the same effective coverage set.
    """
    if not omitted:
        return policy
    drop = {str(pattern) for pattern in omitted}
    required = dict(policy.required_patterns)
    required[session_type] = tuple(
        pattern for pattern in required.get(session_type, ()) if pattern not in drop
    )
    return replace(policy, required_patterns=MappingProxyType(required))


def _stage_evaluator(
    conn, *, for_date, base_template, assignment, candidate_pools, inputs=None, **kwargs
):
    try:
        return evaluate_assignment(
            conn,
            for_date=for_date,
            base_template=base_template,
            assignment=assignment,
            candidate_pools=candidate_pools,
            inputs=inputs,
            **kwargs,
        )
    except Exception as exc:
        raise _PrescriptionEvaluationError(exc) from exc


RESOLVER_STAGES = (
    "dispatch",
    "pool_generation",
    "assignment_search",
    "prescription_evaluation",
    "final_integrity",
)


class ResolverBuildError(ValueError):
    """Structured resolver failure with a stable stage and original cause."""

    def __init__(
        self,
        stage: str,
        message: str,
        *,
        cause: Exception | None = None,
        beam_result=None,
        details: Mapping | None = None,
    ) -> None:
        if stage not in RESOLVER_STAGES:
            raise ValueError(f"unknown resolver failure stage {stage!r}")
        self.stage = stage
        self.code = RESOLVER_STAGE_CODES[stage]
        self.message = message
        self.cause = cause
        self.beam_result = beam_result
        self.details = dict(details or {})
        super().__init__(message)

    def as_dict(self) -> dict:
        return {
            "code": self.code,
            "stage": self.stage,
            "message": self.message,
            "cause": None if self.cause is None else {
                "type": type(self.cause).__name__,
                "message": str(self.cause),
            },
            "beam": (
                self.beam_result.as_dict() if self.beam_result is not None else None
            ),
            "details": self.details,
        }


@dataclass(frozen=True)
class ResolvedPrescription:
    """Resolved exercise assignment together with the decision and provenance data."""

    prescription: Prescription
    assignment: tuple[tuple[str, str], ...]
    template_digest: str
    policy_digest: str
    catalogue_digest: str
    input_hash: str
    beam: beam_mod.BeamResult
    pools: generator.CandidatePools
    generated_session: dict
    #: Resolved session seed and its provenance (override/stored/entropy).
    seed: int = 0
    seed_source: str = "pinned"


# Canonicalisation lives in `canonical.py` so the fingerprint and the core-boundary input
# document share one serializer. The private aliases keep this module's call sites unchanged.
_canonical = canonical
_dtype_info = dtype_info


def _snapshot_slots(pools, assignment: tuple[tuple[str, str], ...]) -> list[dict]:
    selected = dict(assignment)
    return [
        {
            "id": slot.id,
            "exercise_id": selected.get(slot.id),
            "sets": slot.sets,
            "reps_low": slot.reps_low,
            "reps_high": slot.reps_high,
            "rir_low": slot.rir_low,
            "rir_high": slot.rir_high,
            "rest_s": slot.rest_s,
            "essential": slot.essential,
            "load_source": slot.load_source,
            "power": slot.power,
            "quality_stop": slot.quality_stop,
        }
        for slot in pools.template.slots if slot.id in selected
    ]


def prescription_input_fingerprint(
    *,
    for_date: str,
    session_type: str,
    assignment: tuple[tuple[str, str], ...],
    template_digest: str,
    policy_digest: str,
    catalogue_digest: str,
    stimulus_digest: str,
    inputs: EvaluationInputs,
    resolved,
    resolver_settings: ResolverSettings,
    candidate_pools,
    beam_config: beam_mod.BeamConfig | None = None,
    seed: int | None = None,
) -> str:
    """Fingerprint the material build/evaluation inputs and candidate pools.

    This is an audit fingerprint of the resolver's actual inputs, not a promise that changing
    unrelated database rows cannot change a later build. Candidate pools and resolved feature
    settings are included; unordered mappings are sorted canonically.

    Each component is canonicalised once and represented in the envelope by its SHA-256
    content digest. The envelope itself holds only primitives, so the full inputs document is
    not walked a second time simply to wrap the existing canonical trees.
    """
    payload = {
        "fingerprint_version": PRESCRIPTION_INPUT_FINGERPRINT_VERSION,
        "evaluator_version": role_quality.VERSION,
        "role_quality_config": role_quality.config_digest(),
        "for_date": for_date,
        "session_type": session_type,
        "assignment": assignment,
        "template_digest": template_digest,
        "policy_digest": policy_digest,
        "catalogue_digest": catalogue_digest,
        "stimulus_digest": stimulus_digest,
        "inputs_digest": content_digest(inputs, path="inputs"),
        "resolved_settings_digest": content_digest(
            resolved, path="resolved_settings"
        ),
        "resolver_settings_digest": content_digest(
            resolver_settings, path="resolver_settings"
        ),
        "candidate_pools_digest": content_digest(
            candidate_pools, path="candidate_pools"
        ),
        "beam_config_digest": content_digest(
            beam_config or beam_mod.BeamConfig(), path="beam_config"
        ),
        # The session seed is a material ordering input (issue #113 stage 3):
        # the same pools under a different seed are a different build.
        "seed": seed,
    }
    body = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def build_resolved(
    conn,
    *,
    for_date: str,
    session_type: str,
    inputs: EvaluationInputs,
    policy=None,
    settings: ResolverSettings | None = None,
    beam_config: beam_mod.BeamConfig | None = None,
    store: StoreView | DocumentView | None = None,
    seed: int | None = None,
    seed_source: str | None = None,
) -> ResolvedPrescription:
    """Run the resolver inside one shared clean-set snapshot.

    The beam evaluates four complete assignments and each nested build reads the same
    history. The snapshot makes those reads one query per distinct filter for this build,
    without creating a cross-request cache.

    `store` is the caller's read seam when it already has one (the engine's build). Passing it
    keeps the build's single configuration read instead of resolving the settings again.

    `seed` is the stored/explicit session seed the adapter looked up for a
    regeneration; resolution (override, stored, entropy) happens once in
    `_build_resolved` and the resolved seed/source land in the snapshot.
    """
    store = store or StoreView.from_connection(conn, for_date)
    with store.snapshot():
        return _build_resolved(
            store,
            for_date=for_date,
            session_type=session_type,
            inputs=inputs,
            policy=policy,
            settings=settings,
            beam_config=beam_config,
            seed=seed,
            seed_source=seed_source,
        )


def _templates_body(inputs) -> str | None:
    """The injected session-template document, when the caller carries one."""
    return None if inputs.config is None else inputs.config.session_types


def _minimum_session_config(inputs) -> minimum_session.MinimumSessionConfig:
    """The minimum-session document from the build's bundle, or the file for an adapter build."""
    document = None if inputs.config is None else inputs.config.minimum_session
    if document is not None:
        return minimum_session.MinimumSessionConfig.from_document(document)
    return minimum_session.MinimumSessionConfig.load()


def _resolver_setup(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    session_type: str,
    inputs: EvaluationInputs,
    policy,
    settings: ResolverSettings | None,
    beam_config: beam_mod.BeamConfig | None,
) -> tuple[EvaluationInputs, Any, ResolverSettings, beam_mod.BeamConfig]:
    """Resolve the effective settings, policy and beam configuration for one build.

    The beam width stays fixed; only how many finalists get a full evaluation is a setting,
    and its effective value is frozen into ``generated_session.beam_config``. An accessory-only
    request from a direct caller (preview/CLI) also supplies the minimum-session guards that
    the web form normally sends.
    """
    settings = settings or store.resolver_settings
    effective_beam_config = beam_config or beam_mod.BeamConfig(
        max_full_evaluations=settings.full_evaluations
    )
    entities = store.taxonomy.entities if store.taxonomy is not None else None
    policy = policy or (
        resolver_policy.ResolverPolicy.from_text(
            inputs.config.resolver_policy,
            entities=entities,
            templates_body=inputs.config.session_types,
            collections_document=inputs.config.collections,
            patterns_document=inputs.config.patterns,
        )
        if inputs.config is not None else resolver_policy.ResolverPolicy.load()
    )
    # One policy per build: the evaluator validates against this, not a re-parse per candidate.
    inputs = replace(inputs, resolver_policy=policy)
    if not settings.enabled:
        raise ResolverBuildError(
            "dispatch", "resolver is disabled; enable it or use the fixed path",
            details={"for_date": for_date, "session_type": session_type},
        )
    if session_type == minimum_session.ACCESSORY_SESSION_TYPE and not inputs.minimum_session:
        # Direct callers (resolver preview/CLI) do not pass the web form's default target.
        inputs = replace(
            inputs,
            minimum_session=True,
            minimum_accessories_only=True,
            minimum_target_minutes=(
                inputs.minimum_target_minutes
                if inputs.minimum_target_minutes is not None
                else _minimum_session_config(inputs).default_target_minutes
            ),
        )
    try:
        inputs.validate_for_resolver()
    except ValueError as exc:
        raise ResolverBuildError(
            "prescription_evaluation", str(exc), cause=exc,
            details={"for_date": for_date, "session_type": session_type},
        ) from exc
    return inputs, policy, settings, effective_beam_config


def _apply_minimum_session_shape(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    session_type: str,
    inputs: EvaluationInputs,
    policy,
    settings: ResolverSettings,
    seed: int,
):
    """Shape a minimum session and relax required-pattern coverage to match it.

    Returns ``(shape, inputs, policy)``; ``shape`` is ``None`` for a normal session. A slot the
    athlete can no longer perform may be dropped, but only because the athlete asked for a
    minimum session, and never when it is the main lift.
    """
    if not inputs.minimum_session:
        return None, inputs, policy
    try:
        shape = minimum_session.build_resolver_shape(
            store,
            for_date=for_date,
            session_type=session_type,
            target_minutes=inputs.minimum_target_minutes or 45,
            include_main=inputs.minimum_include_main,
            accessories_only=inputs.minimum_accessories_only,
        )
    except Exception as exc:
        raise ResolverBuildError(
            "dispatch", f"minimum-session shape failed: {exc}", cause=exc,
            details={"for_date": for_date, "session_type": session_type},
        ) from exc
    required = dict(policy.required_patterns)
    if session_type == minimum_session.ACCESSORY_SESSION_TYPE:
        # Accessory-only has no main-lift coverage contract. Its candidate pools still go
        # through the normal eligibility and redundancy checks below.
        required[session_type] = ()
        shape.note["retained_patterns"] = sorted(shape.retained_patterns)
        shape.note["omitted_required_patterns"] = []
    else:
        empty_required = dict(policy.required_patterns)
        empty_required[session_type] = ()
        permissive = replace(
            policy, required_patterns=MappingProxyType(empty_required)
        )
        try:
            all_pools = generator.candidate_pools(
                store=store,
                for_date=for_date, session_type=session_type,
                policy=permissive, settings=settings, allow_empty_slots=True,
                templates_body=_templates_body(inputs), seed=seed,
            )
        except Exception as exc:
            raise ResolverBuildError(
                "pool_generation",
                f"candidate pools for minimum-session shape failed: {exc}",
                cause=exc,
                details={"for_date": for_date, "session_type": session_type},
            ) from exc
        # An explicit minimum session may drop a slot the athlete can no longer do:
        # an upper-body injury can leave the essential bench-support slot with no
        # eligible candidate, which would otherwise make a lower-body session
        # impossible. The main lift is never dropped, and this path only runs when the
        # athlete asked for a minimum session, so it is never an automatic choice.
        main_slot = all_pools.main_slot
        main_id = main_slot.id if main_slot is not None else None
        kept_slots = []
        omitted_slot_objects = []
        omitted_slots: list[dict[str, Any]] = []
        for slot in shape.template.slots:
            if not (all_pools.pools.get(slot.id) or ()) and slot.id != main_id:
                omitted_slot_objects.append(slot)
                continue
            kept_slots.append(slot)
        if omitted_slot_objects:
            omitted_slots = [
                {
                    "slot": slot.id,
                    **(dict(all_pools.omission.get(slot.id) or {}) or _UNKNOWN_OMISSION),
                }
                for slot in omitted_slot_objects
            ]
            shape = replace(
                shape,
                template=shape.template.pruned({slot.id for slot in kept_slots}),
                note={
                    **shape.note,
                    "omitted_slots": omitted_slots,
                },
            )
            # An empty pool has no candidate patterns; use the omitted slot's blueprint
            # patterns so the required-pattern filter can drop them deliberately.
            taxonomy = exercises.taxonomy().entities
            patterns_view = {
                slot_id: dict(patterns)
                for slot_id, patterns in all_pools.candidate_patterns.items()
            }
            for slot in omitted_slot_objects:
                bucket = patterns_view.setdefault(slot.id, {})
                for exercise_id in slot.members:
                    pattern = (taxonomy.get(exercise_id) or {}).get("pattern")
                    if pattern:
                        bucket[exercise_id] = pattern
        else:
            patterns_view = all_pools.candidate_patterns
        retained_ids = {slot.id for slot in shape.template.slots}
        omitted_ids = {slot.id for slot in all_pools.template.slots} - retained_ids
        _taxonomy = (
            store.taxonomy.entities if store.taxonomy is not None
            else exercises.taxonomy().entities
        )
        kept, dropped, retained_patterns, _omitted_patterns = _minimum_required_patterns(
            required, session_type, retained_ids, omitted_ids, patterns_view,
            all_pools.pattern_registry,
            blueprint_patterns={
                str(pattern)
                for slot in all_pools.template.slots
                for exercise_id in slot.members
                if (pattern := (_taxonomy.get(exercise_id) or {}).get("pattern"))
            },
        )
        required[session_type] = tuple(kept)
        shape.note["retained_patterns"] = sorted(retained_patterns)
        shape.note["omitted_required_patterns"] = sorted(dropped)
        if omitted_slot_objects:
            shape.note["modification"] = _modification_payload(
                omitted_slots, sorted(dropped)
            )
    policy = replace(policy, required_patterns=MappingProxyType(required))
    inputs = replace(
        inputs, minimum_session=False, minimum_accessories_only=False,
        resolver_policy=policy,
    )
    return shape, inputs, policy


def _candidate_pools_with_fallback(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    session_type: str,
    inputs: EvaluationInputs,
    policy,
    settings: ResolverSettings,
    shape,
    seed: int,
):
    """Generate candidate pools, pruning empty non-main slots when a pool cannot be built.

    A blocked support slot must not discard an otherwise trainable session: keep the main lift
    and every safe slot, retry with the pruned template, and return the omission note so the
    prescription records why the session is shorter. Returns
    ``(pools, policy, inputs, modification_note)``.
    """
    try:
        pools = generator.candidate_pools(
            store=store,
            for_date=for_date,
            session_type=session_type,
            policy=policy,
            settings=settings,
            template=shape.template if shape else None,
            templates_body=_templates_body(inputs),
            seed=seed,
        )
        policy = _relax_required_patterns(
            policy, session_type, pools.omitted_required_patterns
        )
        inputs = replace(inputs, resolver_policy=policy)
        return pools, policy, inputs, None
    except Exception as exc:
        # A blocked support slot must not discard an otherwise trainable session. Keep the
        # main lift and every safe slot, and record the omission in the prescription note.
        base_template = (
            shape.template if shape is not None
            else templates.SessionTemplate.from_document(
                session_type, inputs.config.session_types,
                collections_document=inputs.config.collections,
                entities=(store.taxonomy.entities if store.taxonomy is not None else None),
                patterns_document=inputs.config.patterns,
            )
            if inputs.config is not None
            else templates.SessionTemplate.load(session_type)
        )
        try:
            detail = generator.candidate_pools(
                store=store,
                for_date=for_date,
                session_type=session_type,
                policy=policy,
                settings=settings,
                template=base_template,
                allow_empty_slots=True,
                templates_body=_templates_body(inputs),
                seed=seed,
            )
        except Exception:
            raise ResolverBuildError(
                "pool_generation", f"candidate pool generation failed: {exc}",
                cause=exc,
                details={"for_date": for_date, "session_type": session_type},
            ) from exc
        if (
            session_type != minimum_session.ACCESSORY_SESSION_TYPE
            and (detail.main_slot is None or not detail.pools.get(detail.main_slot.id))
        ):
            raise ResolverBuildError(
                "pool_generation",
                f"no automatically eligible candidate for the {session_type} main lift",
                cause=exc,
                details={
                    "for_date": for_date,
                    "session_type": session_type,
                    "no_main_lift": True,
                },
            ) from exc
        pruned = _prune_empty_slots(detail, base_template, policy, session_type)
        if pruned is None:
            raise ResolverBuildError(
                "pool_generation", f"candidate pool generation failed: {exc}",
                cause=exc,
                details={"for_date": for_date, "session_type": session_type},
            ) from exc
        pruned_template, policy, modification_note = pruned
        # The evaluator validates against inputs.resolver_policy, not the local variable.
        inputs = replace(inputs, resolver_policy=policy)
        try:
            pools = generator.candidate_pools(
                store=store,
                for_date=for_date,
                session_type=session_type,
                policy=policy,
                settings=settings,
                template=pruned_template,
                templates_body=_templates_body(inputs),
                seed=seed,
            )
        except Exception as retry:
            raise ResolverBuildError(
                "pool_generation",
                f"candidate pool generation failed after an injury-modified shape: {retry}",
                cause=retry,
                details={"for_date": for_date, "session_type": session_type},
            ) from retry
        policy = _relax_required_patterns(
            policy, session_type, pools.omitted_required_patterns
        )
        inputs = replace(inputs, resolver_policy=policy)
        return pools, policy, inputs, modification_note


def _search_assignments(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    session_type: str,
    pools: generator.CandidatePools,
    inputs: EvaluationInputs,
    settings: ResolverSettings,
    effective_beam_config: beam_mod.BeamConfig,
    seed: int,
):
    """Run the bounded beam over the candidate pools and return its result.

    The enriched history is loaded once and shared by every full evaluation; the engine slices
    it to ``for_date`` itself, so finalists do not repeat the same queries and enrichment.
    """
    features = getattr(store, "features", None)
    thresholds = getattr(features, "thresholds", None)
    e1rm_rep_caps = (
        None if thresholds is None else (
            thresholds.e1rm_max_reliable_reps,
            thresholds.e1rm_max_usable_reps,
        )
    )
    history = History.from_store(
        store,
        entities=store.taxonomy.entities if store.taxonomy is not None else None,
        e1rm_rep_caps=e1rm_rep_caps,
    )
    if inputs.policy_result is None:
        from strength_coach.prescribe import engine as engine_mod

        inputs = replace(
            inputs,
            policy_result=engine_mod.evaluate_build_policy(
                store,
                for_date=for_date,
                history=history,
                document=inputs.document,
            ),
        )
    try:
        # Bounded-search escalation (issue #113 stage 3): seeded pool
        # order decides which finalists a binding width/cap/budget
        # keeps, so a truncated search with no feasible finalist is
        # retried wider (same seed, same pools) before failing. An
        # exhaustive infeasible result is final. The escalation factor
        # is search mechanism, not policy; the configured beam config
        # remains the first-pass budget.
        config = effective_beam_config
        result = None
        for attempt in range(3):
            result = beam_mod.search(
                store,
                for_date=for_date,
                base_template=pools.template,
                candidates=pools.pools,
                config=config,
                structure=beam_mod.BeamStructure(
                    required_patterns=pools.required_patterns,
                    patterns_by_slot=pools.candidate_patterns,
                    known_history=getattr(pools, "known_history", frozenset()),
                ),
                inputs=inputs,
                evaluator=_stage_evaluator,
                evaluator_kwargs={
                    "history": history,
                    "injury_preference_enabled": settings.injury_preference_enabled,
                },
                seed=seed,
            )
            if isinstance(result, beam_mod.BeamResult):
                result = replace(
                    result,
                    search_attempts=attempt + 1,
                    beam_config_used=config,
                )
            if getattr(result, "best", None) is not None or getattr(result, "exhaustive", True):
                break
            config = beam_mod.BeamConfig(
                width=config.width * 4,
                max_candidates_per_slot=config.max_candidates_per_slot * 2,
                max_full_evaluations=config.max_full_evaluations * 4,
            )
    except _PrescriptionEvaluationError as exc:
        raise ResolverBuildError(
            "prescription_evaluation",
            f"prescription evaluation failed: {exc.cause}",
            cause=exc.cause,
            details={"for_date": for_date, "session_type": session_type},
        ) from exc
    except Exception as exc:
        raise ResolverBuildError(
            "assignment_search", f"assignment search failed: {exc}", cause=exc,
            details={"for_date": for_date, "session_type": session_type},
        ) from exc
    if result is None:  # pragma: no cover - the search loop always runs
        raise ResolverBuildError(
            "assignment_search",
            "assignment search returned no result",
            details={"for_date": for_date, "session_type": session_type},
        )
    pending = inputs.pending
    if pending is not None:
        from strength_coach.prescribe import engine as engine_mod

        seen: set[str] = set()
        for evaluation in getattr(result, "evaluated", ()):
            for target in getattr(evaluation, "calibration_targets", ()):
                calibration_id = engine_mod.calibration_id_for(target, for_date)
                if calibration_id in seen:
                    continue
                seen.add(calibration_id)
                pending.append(target)
    return result


def _validated_best(
    *, result, pools: generator.CandidatePools, policy, session_type: str,
    entities=None,
):
    """Return the beam winner only if the final build preserved what was searched.

    A finalist is evaluated through the normal prescription pipeline, so a winner that lost
    its assignment, replaced the session or changed its type means the resolver would publish
    a plan the athlete did not ask for. That is a build failure, not a silent fallback.
    """
    if result.best is None:
        raise ResolverBuildError(
            "assignment_search",
            "resolver found no feasible assignment; " + result.reason,
            beam_result=result,
            details={"pools": [len(v) for v in pools.pools.values()]},
        )
    best = result.best
    structural = generator.required_pattern_violations(
        pools.template,
        dict(best.assignment),
        policy,
        entities if entities is not None else exercises.taxonomy().entities,
        pools.pattern_registry,
    )
    if structural:
        raise ResolverBuildError(
            "final_integrity",
            "resolver assignment violates required patterns: " + "; ".join(structural),
            beam_result=result,
        )
    if not best.assignment_preserved or best.session_replaced:
        raise ResolverBuildError(
            "final_integrity",
            "resolver best assignment was not preserved: "
            + (best.infeasibility_reason or "unknown reason"),
            beam_result=result,
        )
    if best.prescription.session_type != session_type:
        raise ResolverBuildError(
            "final_integrity",
            f"resolver final session type {best.prescription.session_type!r} "
            f"does not match requested {session_type!r}",
            beam_result=result,
        )
    return best


def _prescription_input_hash(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    session_type: str,
    best,
    pools: generator.CandidatePools,
    inputs: EvaluationInputs,
    settings: ResolverSettings,
    effective_beam_config: beam_mod.BeamConfig,
    result,
    seed: int,
) -> str:
    """Fingerprint the material inputs so a stored snapshot can be checked for drift."""
    try:
        # The build's own settings when they were injected: hashing a fresh copy would let the
        # fingerprint describe settings the prescription was not built from.
        resolved_settings = inputs.features or store.features
        role_config = role_quality.RoleQualityConfig.from_document(
            inputs.config.role_quality if inputs.config is not None
            else store.config.role_quality
        )
        entities = (
            store.taxonomy.entities
            if store.taxonomy is not None else exercises.taxonomy().entities
        )
        stimulus_digest = content_digest(
            role_quality.stimulus_ratings(
                entities=entities, demands=store.demands, config=role_config,
            ),
            path="stimulus_ratings",
        )
        return prescription_input_fingerprint(
            for_date=for_date,
            session_type=session_type,
            assignment=best.assignment,
            template_digest=pools.template.digest,
            policy_digest=pools.policy_digest,
            catalogue_digest=pools.catalogue_digest,
            stimulus_digest=stimulus_digest,
            inputs=inputs,
            resolved=resolved_settings,
            resolver_settings=settings,
            candidate_pools=pools.pools,
            beam_config=effective_beam_config,
            seed=seed,
        )
    except Exception as exc:
        raise ResolverBuildError(
            "final_integrity", f"prescription fingerprint failed: {exc}", cause=exc,
            beam_result=result,
        ) from exc


def _generated_session_snapshot(
    *,
    for_date: str,
    session_type: str,
    best,
    pools: generator.CandidatePools,
    input_hash: str,
    pending_ratings: list[str],
    effective_beam_config: beam_mod.BeamConfig,
    result,
    seed: int,
    seed_source: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build and validate the generated-session snapshot plus its metadata twin.

    The snapshot is the immutable audit record of the build. ``metadata`` is the same payload
    without the request identity, plus the pending confirmations and the snapshot itself, and
    is what the prescription note carries.
    """
    used_beam_config = (
        getattr(result, "beam_config_used", None) or effective_beam_config
    )
    search_attempts = int(getattr(result, "search_attempts", 1))
    generated_session = {
        "choose_one": {
            group: next(
                (alt for alt in alternatives if alt in dict(best.assignment)), None
            )
            for group, alternatives in pools.template.choose_one
        },
        "for_date": for_date,
        "session_type": session_type,
        "assignment": dict(best.assignment),
        "assignment_order": [list(pair) for pair in best.assignment],
        "seed": int(seed),
        "seed_source": seed_source,
        "slots": _snapshot_slots(pools, best.assignment),
        "template_digest": pools.template.digest,
        "policy_digest": pools.policy_digest,
        "catalogue_digest": pools.catalogue_digest,
        "input_hash": input_hash,
        "fingerprint_version": PRESCRIPTION_INPUT_FINGERPRINT_VERSION,
        "fingerprint_scope": "material build/evaluation inputs, candidate pools, beam config and session seed",
        "beam_config": {
            "width": effective_beam_config.width,
            "max_candidates_per_slot": effective_beam_config.max_candidates_per_slot,
            "max_full_evaluations": effective_beam_config.max_full_evaluations,
        },
        "beam_config_used": {
            "width": used_beam_config.width,
            "max_candidates_per_slot": used_beam_config.max_candidates_per_slot,
            "max_full_evaluations": used_beam_config.max_full_evaluations,
        },
        "search_attempts": search_attempts,
        "candidate_pools": {slot: list(pool) for slot, pool in pools.pools.items()},
        "dwell_ordering": [dict(row) for row in pools.dwell_ordering],
        "beam": result.as_dict(),
        "evaluator": best.as_dict(),
        "top_set": best.prescription.notes.get("top_set"),
    }
    try:
        generated_snapshot.validate_snapshot(generated_session)
    except generated_snapshot.SnapshotError as exc:
        raise ResolverBuildError(
            "final_integrity",
            f"generated-session snapshot is invalid: {exc}",
            beam_result=result,
        ) from exc
    metadata = {
        "assignment": dict(best.assignment),
        "assignment_order": [list(pair) for pair in best.assignment],
        "seed": int(seed),
        "seed_source": seed_source,
        "slots": _snapshot_slots(pools, best.assignment),
        "template_digest": pools.template.digest,
        "policy_digest": pools.policy_digest,
        "catalogue_digest": pools.catalogue_digest,
        "input_hash": input_hash,
        "fingerprint_version": PRESCRIPTION_INPUT_FINGERPRINT_VERSION,
        "fingerprint_scope": "material build/evaluation inputs, candidate pools, beam config and session seed",
        "beam_config": {
            "width": effective_beam_config.width,
            "max_candidates_per_slot": effective_beam_config.max_candidates_per_slot,
            "max_full_evaluations": effective_beam_config.max_full_evaluations,
        },
        "beam_config_used": {
            "width": used_beam_config.width,
            "max_candidates_per_slot": used_beam_config.max_candidates_per_slot,
            "max_full_evaluations": used_beam_config.max_full_evaluations,
        },
        "search_attempts": search_attempts,
        "candidate_pools": {slot: list(pool) for slot, pool in pools.pools.items()},
        "dwell_ordering": [dict(row) for row in pools.dwell_ordering],
        "beam": result.as_dict(),
        "evaluator": best.as_dict(),
        "top_set": best.prescription.notes.get("top_set"),
        "pending_ratings": pending_ratings,
        "choose_one": generated_session["choose_one"],
        "pool_warnings": list(pools.warnings),
        "omitted_required_patterns": list(pools.omitted_required_patterns),
        "generated_session": generated_session,
    }
    return generated_session, metadata


def _apply_resolver_notes(
    *,
    prescription: Prescription,
    modification_note: dict[str, Any] | None,
    shape,
    requested_inputs: EvaluationInputs,
    metadata: dict[str, Any],
) -> Prescription:
    """Attach modification, minimum-session and resolver notes, then add their warnings."""
    notes = dict(prescription.notes)
    modification = modification_note
    if modification is None and shape is not None:
        modification = shape.note.get("modification")
    if modification is not None:
        key = (
            "injury_modified" if modification.get("cause") == "injury"
            else "modified_session"
        )
        notes[key] = dict(modification)
    if shape is not None:
        note = dict(shape.note)
        after = minimum_session.estimate_minutes(prescription.items)
        note["after_minutes"] = after
        note["status"] = "applied" if after <= note["target_minutes"] else "partial"
        note["reason"] = (
            f"estimated {note['before_minutes']:.1f} -> {after:.1f} min; "
            f"target {note['target_minutes']} min"
            if note["status"] == "applied"
            else f"floors reached at {after:.1f} min; target {note['target_minutes']} min"
        )
        notes["minimum_session"] = note
    notes["resolver"] = metadata
    warnings = tuple(prescription.warnings)
    # Pattern-enablement/disablement diagnostics are produced while building the
    # candidate pools. Surface them on the same warning list the UI already renders.
    for warning in metadata.get("pool_warnings") or ():
        text = str(warning)
        if text not in warnings:
            warnings += (text,)
    injury_modification = notes.get("injury_modified")
    neutral_modification = notes.get("modified_session")
    applied_modification = injury_modification or neutral_modification
    if isinstance(applied_modification, Mapping) and applied_modification.get("applied"):
        omitted = ", ".join(
            str(item.get("slot"))
            for item in applied_modification.get("omitted_slots") or ()
            if isinstance(item, Mapping)
        )
        prefix = "injury-modified" if injury_modification else "modified"
        warnings += (f"{prefix} session: omitted {omitted}",)
    if (
        shape is not None
        and shape.note.get("accessories_only")
        and requested_inputs.top_set_intent in ("preferred", "required")
    ):
        warnings += (
            "Top set not applied: accessory-only minimum session has no main lift",
        )
    return replace(prescription, notes=notes, warnings=warnings)


def _build_resolved(
    store: StoreView | DocumentView,
    *,
    for_date: str,
    session_type: str,
    inputs: EvaluationInputs,
    policy=None,
    settings: ResolverSettings | None = None,
    beam_config: beam_mod.BeamConfig | None = None,
    seed: int | None = None,
    seed_source: str | None = None,
) -> ResolvedPrescription:
    """Run the generator/beam/evaluator path and return the already-built final prescription.

    Each stage is a named helper so a failure is attributed to one resolver phase: setup,
    minimum-session shaping, candidate pools with the injury-modified fallback, the bounded
    beam search, final-integrity checks, provenance and notes. The evaluator's winning build
    is the final prescription; it is never rebuilt here.
    """
    store.required_target()
    inputs, policy, settings, effective_beam_config = _resolver_setup(
        store,
        for_date=for_date,
        session_type=session_type,
        inputs=inputs,
        policy=policy,
        settings=settings,
        beam_config=beam_config,
    )
    # One seed resolution per build (issue #113 stage 3): override wins,
    # then the stored regeneration seed the adapter looked up, then entropy.
    try:
        if seed is not None and seed_source is not None:
            # The adapter already resolved once for this prescription (so a
            # fallback rebuild reuses the same draw and source label).
            resolved_seed = validate_seed(seed)
        else:
            resolved_seed, seed_source = resolve_seed(
                seed, settings.rust_seed_override
            )
    except SeedError as exc:
        raise ResolverBuildError(
            "dispatch", str(exc), cause=exc,
            details={"for_date": for_date, "session_type": session_type},
        ) from exc
    requested_inputs = inputs
    shape, inputs, policy = _apply_minimum_session_shape(
        store,
        for_date=for_date,
        session_type=session_type,
        inputs=inputs,
        policy=policy,
        settings=settings,
        seed=resolved_seed,
    )
    pools, policy, inputs, modification_note = _candidate_pools_with_fallback(
        store,
        for_date=for_date,
        session_type=session_type,
        inputs=inputs,
        policy=policy,
        settings=settings,
        shape=shape,
        seed=resolved_seed,
    )
    result = _search_assignments(
        store,
        for_date=for_date,
        session_type=session_type,
        pools=pools,
        inputs=inputs,
        settings=settings,
        effective_beam_config=effective_beam_config,
        seed=resolved_seed,
    )
    best = _validated_best(
        result=result,
        pools=pools,
        policy=policy,
        session_type=session_type,
        entities=(
            store.taxonomy.entities if store.taxonomy is not None else None
        ),
    )
    input_hash = _prescription_input_hash(
        store,
        for_date=for_date,
        session_type=session_type,
        best=best,
        pools=pools,
        inputs=inputs,
        settings=settings,
        effective_beam_config=effective_beam_config,
        result=result,
        seed=resolved_seed,
    )
    # A suggestion only blocks the start when an explicit can_do is required. With the
    # default auto_requires_can_do=false, unrated candidates are startable and the resolver
    # must not resurrect a pending confirmation the generator deliberately cleared.
    pending_ratings = (
        sorted({
            exercise_id
            for slot in pools.template.slots
            if (exercise_id := dict(best.assignment).get(slot.id))
            and exercise_id in pools.suggestions.get(slot.id, ())
        })
        if settings.require_can_do
        else []
    )
    generated_session, metadata = _generated_session_snapshot(
        for_date=for_date,
        session_type=session_type,
        best=best,
        pools=pools,
        input_hash=input_hash,
        pending_ratings=pending_ratings,
        effective_beam_config=effective_beam_config,
        result=result,
        seed=resolved_seed,
        seed_source=seed_source,
    )
    prescription = _apply_resolver_notes(
        prescription=best.prescription,
        modification_note=modification_note,
        shape=shape,
        requested_inputs=requested_inputs,
        metadata=metadata,
    )
    return ResolvedPrescription(
        prescription=prescription,
        assignment=best.assignment,
        template_digest=pools.template.digest,
        policy_digest=pools.policy_digest,
        catalogue_digest=pools.catalogue_digest,
        input_hash=input_hash,
        beam=result,
        pools=pools,
        generated_session=generated_session,
        seed=resolved_seed,
        seed_source=seed_source,
    )

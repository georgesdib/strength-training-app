"""Reusable validity checks for a finished prescription.

`validate_prescription` is the executability check the engine runs during a build.
`validate_prescription_output` rebuilds the read-only rule context from an input document
and checks a finished plan against it, so callers can audit a stored, replayed or tampered
output without trusting the build's own `issues` field.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from strength_coach.features import volume as volume_feature
from strength_coach.prescribe import generator, resolver_policy, templates
from strength_coach.prescribe import minimum_session as minimum_session_mod
from strength_coach.prescribe.engine import validate_prescription
from strength_coach.prescribe.inputs import PrescriptionInputs
from strength_coach.prescribe.models import Prescription
from strength_coach.prescribe.store_view import DocumentView
from strength_coach.rules import History, RuleContext
from strength_coach.rules.loader import load_document_text
from strength_coach.utils import exercises as exercises_mod


def _session_type_issues(inputs: PrescriptionInputs, prescription: Prescription) -> list[str]:
    """Report a session-type change that the document does not authorise."""
    if prescription.session_type == inputs.session_type:
        return []
    notes = prescription.notes if isinstance(prescription.notes, Mapping) else {}
    accessory = minimum_session_mod.ACCESSORY_SESSION_TYPE
    allowed = prescription.session_type == accessory and (
        inputs.session_type == accessory or inputs.minimum_accessories_only
    )
    if not allowed and inputs.apply_drop and notes.get("drop"):
        allowed = prescription.session_type in {
            "technique",
            f"volume_fill_{inputs.session_type}",
        }
    if allowed:
        return []
    return [
        f"SESSION_TYPE_MISMATCH:{inputs.session_type}->{prescription.session_type}"
    ]


def _assignment_pairs(resolver_meta: Mapping[str, Any]) -> list[tuple[str, str]] | None:
    """Ordered slot/exercise pairs from resolver metadata, or None when it has none."""
    assignment = resolver_meta.get("assignment")
    if not isinstance(assignment, Mapping) or not assignment:
        return None
    expected = {str(slot): str(exercise) for slot, exercise in assignment.items()}
    pairs: list[tuple[str, str]] = []
    order = resolver_meta.get("assignment_order")
    if isinstance(order, Sequence) and not isinstance(order, (str, bytes)):
        for pair in order:
            if (
                isinstance(pair, Sequence)
                and not isinstance(pair, (str, bytes))
                and len(pair) == 2
                and all(isinstance(value, str) for value in pair)
            ):
                pairs.append((pair[0], pair[1]))
    if not pairs or dict(pairs) != expected:
        pairs = list(expected.items())
    return pairs


def _item_structure_issues(
    items, slots: Sequence[tuple[str, set[str]]] | None, *, label: str,
) -> list[str]:
    """Check the items are an ordered subset of the structure's slots."""
    if slots is None:
        return []
    allowed_all: set[str] = set()
    for _slot_id, allowed in slots:
        allowed_all.update(allowed)
    cursor = 0
    for item in items:
        while cursor < len(slots) and item.exercise_id not in slots[cursor][1]:
            cursor += 1
        if cursor == len(slots):
            kind = (
                "EXERCISE_MISMATCH"
                if item.exercise_id not in allowed_all
                else "ORDER_MISMATCH"
            )
            return [f"{label}_{kind}:{item.exercise_id}"]
        cursor += 1
    return []


def _fixed_template_slots(
    inputs: PrescriptionInputs, view: DocumentView, prescription: Prescription,
) -> list[tuple[str, set[str]]] | None:
    """Slots allowed for a fixed-template build: collection membership."""
    template = inputs.template
    if template is None:
        if prescription.session_type not in templates.SESSION_TYPES:
            return None
        template = templates.SessionTemplate.from_document(
            prescription.session_type, view.config.session_types,
            collections_document=view.config.collections,
            entities=(view.taxonomy.entities if view.taxonomy is not None else None),
            patterns_document=view.config.patterns,
        )
    elif any(not slot.members for slot in template.slots):
        template = templates.resolve_collections(
            template, view.config.collections,
            entities=(view.taxonomy.entities if view.taxonomy is not None else None),
            patterns_document=view.config.patterns,
        )
    return [(slot.id, set(slot.members)) for slot in template.slots]


def _required_pattern_issues(
    inputs: PrescriptionInputs,
    view: DocumentView,
    prescription: Prescription,
    pairs: Sequence[tuple[str, str]],
    taxonomy,
) -> list[str]:
    """Check the resolver assignment covers the session's required patterns."""
    policy = resolver_policy.ResolverPolicy.from_text(
        inputs.config.resolver_policy,
        entities=taxonomy.entities,
        templates_body=inputs.config.session_types,
        collections_document=inputs.config.collections,
        patterns_document=inputs.config.patterns,
    )
    raw_required = tuple(policy.required_patterns.get(prescription.session_type, ()))
    if not raw_required:
        return []
    notes = prescription.notes if isinstance(prescription.notes, Mapping) else {}
    omitted: set[str] = set()
    for key in ("minimum_session", "modified_session", "injury_modified", "resolver"):
        note = notes.get(key)
        if not isinstance(note, Mapping):
            continue
        raw = note.get("omitted_required_patterns") or ()
        if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
            omitted.update(str(pattern) for pattern in raw)
    from strength_coach.utils import pattern_registry as _pattern_registry

    registry = _pattern_registry.registry_from_config(
        inputs.config.patterns, entities=taxonomy.entities
    )
    omitted_keys = {
        volume_feature.volume_target_key(
            str(pattern), registry=registry, unregistered="raw"
        )
        for pattern in omitted
    }
    required: list[str] = []
    for pattern in raw_required:
        key = volume_feature.volume_target_key(
            str(pattern), registry=registry, unregistered="raw"
        )
        if str(pattern) in omitted or key in omitted_keys:
            continue
        required.append(key)
    if not required:
        return []
    patterns_by_slot: dict[str, set[str]] = {}
    for slot_id, exercise_id in pairs:
        pattern = taxonomy.entities.get(exercise_id, {}).get("pattern")
        key = (
            volume_feature.volume_target_key(str(pattern), registry=registry)
            if pattern else None
        )
        patterns_by_slot[slot_id] = {key} if key else set()
    if generator.patterns_assignable(required, patterns_by_slot):
        return []
    missing = sorted({
        key for key in required
        if not any(key in patterns for patterns in patterns_by_slot.values())
    })
    if missing:
        return [f"REQUIRED_PATTERN_MISSING:{key}" for key in missing]
    return ["REQUIRED_PATTERN_SLOT_CONFLICT"]


def _volume_time_issues(
    inputs: PrescriptionInputs,
    view: DocumentView,
    prescription: Prescription,
    constraint_vetoed: bool,
) -> list[str]:
    """Check the bounds the volume/minimum-session/time fit stages enforce."""
    cfg = minimum_session_mod.MinimumSessionConfig.from_document(
        view.config.minimum_session,
    )
    issues: list[str] = []
    if prescription.session_type == minimum_session_mod.ACCESSORY_SESSION_TYPE:
        for item in prescription.items:
            if not item.essential and item.sets > cfg.accessory_max_sets:
                issues.append(
                    f"ACCESSORY_SETS_OVER_CAP:{item.exercise_id}:{item.sets}>"
                    f"{cfg.accessory_max_sets}"
                )
    target = int(inputs.derived.required_minutes) if inputs.derived is not None else 0
    unknown_load = any(
        item.load_kg is None or item.unknown_load_reason is not None
        for item in prescription.items
    )
    if target <= 0 or constraint_vetoed or unknown_load:
        return issues
    estimated = minimum_session_mod.estimate_minutes(prescription.items, cfg)
    if estimated <= target:
        return issues
    at_floors = all(
        item.sets <= (
            cfg.main_lift_floor_sets if item.essential else cfg.accessory_floor_sets
        )
        for item in prescription.items
    )
    if not at_floors or (
        len(prescription.items) > 1 and any(not item.essential for item in prescription.items)
    ):
        issues.append(f"SESSION_TIME_OVER_TARGET:{estimated:g}>{target}")
    return issues


def validate_prescription_output(
    inputs: PrescriptionInputs,
    prescription: Prescription,
) -> tuple[str, ...]:
    """Check a finished prescription against the document it claims to come from.

    This runs without a database, a config directory or a clock. It reuses the engine's
    executability predicate (loads, effort windows, spinal cap) and adds checks that stand
    outside that predicate: date and rule-document identity, authorised session-type changes,
    sequential order indexes, catalogue membership, positive set/rep/increment values, and
    stored constraints re-evaluated on the final exercise list.
    """
    if inputs.derived is None:
        raise ValueError("validate_prescription_output requires the derived block")
    if inputs.history is None:
        raise ValueError("validate_prescription_output requires the history block")
    taxonomy = exercises_mod.Taxonomy.from_document(
        inputs.catalogue.taxonomy,
        inputs.catalogue.overrides.get("taxonomy") or {},
    )
    view = DocumentView.from_inputs(inputs, taxonomy=taxonomy)
    document = inputs.document or load_document_text(view.config.rule_document)
    resolved = view.features
    context = RuleContext.from_view(
        view,
        end=inputs.for_date,
        rep_ranges=templates.all_rep_ranges(
            body=view.config.session_types,
            collections_document=view.config.collections,
            entities=(view.taxonomy.entities if view.taxonomy is not None else None),
            patterns_document=view.config.patterns,
        ),
        history=History(sets=inputs.history.sets, sessions=inputs.history.sessions),
        spinal_cap=resolved.spinal_cap,
        spinal_costs=resolved.spinal_costs,
        entities=taxonomy.entities,
        decay=resolved.decay,
        e1rm_rep_caps=(
            resolved.thresholds.e1rm_max_reliable_reps,
            resolved.thresholds.e1rm_max_usable_reps,
        ),
    )

    issues: list[str] = []
    if prescription.for_date != inputs.for_date:
        issues.append(f"FOR_DATE_MISMATCH:{inputs.for_date}->{prescription.for_date}")
    if prescription.rule_document_version != document.version:
        issues.append(
            f"RULE_VERSION_MISMATCH:{document.version}->"
            f"{prescription.rule_document_version}"
        )
    issues.extend(_session_type_issues(inputs, prescription))
    if tuple(item.order_index for item in prescription.items) != tuple(
        range(len(prescription.items))
    ):
        issues.append("ORDER_INDEX_NOT_POSITIONAL")

    entities = taxonomy.entities
    for item in prescription.items:
        if item.exercise_id not in entities:
            issues.append(f"UNKNOWN_EXERCISE:{item.exercise_id}")
        if item.sets <= 0:
            issues.append(f"SETS_NOT_POSITIVE:{item.exercise_id}:{item.sets}")
        if item.reps_low <= 0 or item.reps_low > item.reps_high:
            issues.append(
                f"REP_RANGE_INVALID:{item.exercise_id}:{item.reps_low}-{item.reps_high}"
            )
        if item.rounding_increment_kg <= 0:
            issues.append(
                f"INCREMENT_NOT_POSITIVE:{item.exercise_id}:"
                f"{item.rounding_increment_kg}"
            )

    prescribed = {item.exercise_id for item in prescription.items}
    constraint_report = view.constraints(list(prescribed))
    for exercise_id, reason in constraint_report.vetoes:
        if exercise_id in prescribed:
            issues.append(f"CONSTRAINT_VETO:{exercise_id}:{reason}")

    resolver_meta = (
        prescription.notes.get("resolver")
        if isinstance(prescription.notes, Mapping) else None
    )
    if isinstance(resolver_meta, Mapping):
        pairs = _assignment_pairs(resolver_meta)
        if pairs is None:
            issues.append("RESOLVER_ASSIGNMENT_MISSING")
        else:
            pools = resolver_meta.get("candidate_pools")
            slots: list[tuple[str, set[str]]] = []
            for slot_id, exercise_id in pairs:
                if exercise_id not in entities:
                    issues.append(f"RESOLVER_UNKNOWN_EXERCISE:{exercise_id}")
                if isinstance(pools, Mapping):
                    pool = pools.get(slot_id)
                    if (
                        isinstance(pool, Sequence)
                        and not isinstance(pool, (str, bytes))
                        and exercise_id not in pool
                    ):
                        issues.append(
                            f"RESOLVER_EXERCISE_NOT_IN_POOL:{slot_id}:{exercise_id}"
                        )
                slots.append((slot_id, {exercise_id}))
            issues.extend(_item_structure_issues(
                prescription.items, slots, label="ASSIGNMENT",
            ))
            issues.extend(_required_pattern_issues(
                inputs, view, prescription, pairs, taxonomy,
            ))
    else:
        slots = _fixed_template_slots(inputs, view, prescription) or []
        issues.extend(_item_structure_issues(
            prescription.items, slots, label="TEMPLATE",
        ))
    issues.extend(_volume_time_issues(
        inputs, view, prescription,
        bool([v for v in constraint_report.vetoes if v[0] in prescribed]),
    ))

    issues.extend(
        validate_prescription(
            prescription.items, context, document, prescription.session_type,
            inputs.for_date, session_types_body=view.config.session_types,
        )
    )
    return tuple(issues)

"""Reusable validity checks for a finished prescription.

`validate_prescription` is the executability check the engine runs during a build.
`validate_prescription_output` rebuilds the read-only rule context from an input document
and checks a finished plan against it, so callers can audit a stored, replayed or tampered
output without trusting the build's own `issues` field.
"""

from __future__ import annotations

from collections.abc import Mapping

from strength_coach.features import e1rm_decay as e1rm_decay_feature
from strength_coach.prescribe import minimum_session as minimum_session_mod
from strength_coach.prescribe import templates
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
        rep_ranges=templates.all_rep_ranges(body=view.config.session_types),
        history=History(sets=inputs.history.sets, sessions=inputs.history.sessions),
        spinal_cap=resolved.spinal_cap,
        spinal_costs=resolved.spinal_costs,
        entities=taxonomy.entities,
        decay=e1rm_decay_feature.DecayConfig.from_document(view.config.decay),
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
    for exercise_id, reason in view.constraints(list(prescribed)).vetoes:
        if exercise_id in prescribed:
            issues.append(f"CONSTRAINT_VETO:{exercise_id}:{reason}")

    issues.extend(
        validate_prescription(
            prescription.items, context, document, prescription.session_type,
            inputs.for_date,
        )
    )
    return tuple(issues)

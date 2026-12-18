"""Machine-readable prescription decisions, separated from display prose.

`Prescription.warnings` and the free-text `reason`/`note` fields remain presentation and
provenance for the existing UI. This module exposes the facts those messages describe as a
stable, JSON-safe record so a ported core can return facts while Python renders the prose.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from strength_coach.prescribe.models import Prescription, group_payload

DECISION_SCHEMA_VERSION = "prescription-decisions-v1"

# Free-text fields stay in the presentation layer. `reason_code`, `status` and similar
# fields are codes and remain in the decision record.
_PROSE_KEYS = frozenset({
    "description",
    "detail",
    "disclaimer",
    "label",
    "message",
    "note",
    "reason",
    "reasons",
    "recommendation",
    "summary",
    "upgrade",
    "warnings",
})


def _structured(value: Any) -> Any:
    """Plain, recursive copy of structured notes with display text removed."""
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            name = str(key)
            if name in _PROSE_KEYS:
                continue
            if name == "drop" and not isinstance(item, Mapping):
                continue
            result[name] = _structured(item)
        return result
    if isinstance(value, (list, tuple)):
        return [_structured(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [_structured(item) for item in sorted(value, key=repr)]
    return value


def _item_decision(item) -> dict[str, Any]:
    """The structured facts of one prescribed item."""
    vbt = item.vbt
    vbt_payload = None
    if vbt is not None:
        vbt_payload = {
            "target_mps": vbt.target_mps,
            "low_mps": vbt.low_mps,
            "high_mps": vbt.high_mps,
            "rep_count": vbt.rep_count,
            "rir_low": vbt.rir_low,
            "rir_high": vbt.rir_high,
            "scope": vbt.scope,
            "family": vbt.family,
            "n_sets": vbt.n_sets,
            "n_sessions": vbt.n_sessions,
            "calibration_id": vbt.calibration_id,
        }
    return {
        "order_index": item.order_index,
        "exercise_id": item.exercise_id,
        "sets": item.sets,
        "reps_low": item.reps_low,
        "reps_high": item.reps_high,
        "reps_unit": item.reps_unit,
        "load_kg": item.load_kg,
        "load_basis": item.load_basis,
        "rounding_increment_kg": item.rounding_increment_kg,
        "rir_target": item.rir_target,
        "rest_s": item.rest_s,
        "essential": item.essential,
        "effort_model": item.effort_model,
        "quality_stop": item.quality_stop,
        "unknown_load_reason": item.unknown_load_reason,
        "substitution_for": item.substitution_for,
        "time_cap_s": item.time_cap_s,
        "rationale_refs": list(item.rationale_refs),
        "velocity_target": item.velocity_target,
        "vbt": vbt_payload,
        "e1rm_source_sets": item.e1rm_source_sets,
        "e1rm_kg": item.e1rm_kg,
        "e1rm_ref": item.e1rm_ref,
        "e1rm_quality": item.e1rm_quality,
        "e1rm_age_days": item.e1rm_age_days,
        "intensity": item.intensity,
        "load_factor": item.load_factor,
        "flare": item.flare,
        "warmup": [
            {"percent": entry.percent, "reps": entry.reps, "load_kg": entry.load_kg}
            for entry in item.warmup
        ],
        "set_groups": [
            group_payload(group, index)
            for index, group in enumerate(item.set_groups)
        ],
    }


def decision_payload(prescription: Prescription) -> dict[str, Any]:
    """Return the machine-readable facts of a finished prescription.

    Human-readable warnings, reasons and notes are deliberately omitted; they remain on the
    prescription for Python to render. The decision record is deterministic and JSON-safe.
    """
    notes = prescription.notes if isinstance(prescription.notes, Mapping) else {}
    return {
        "schema_version": DECISION_SCHEMA_VERSION,
        "session": {
            "for_date": prescription.for_date,
            "session_type": prescription.session_type,
            "fallback_level": prescription.fallback_level,
            "rule_document_version": prescription.rule_document_version,
            "executable": prescription.executable,
            "time_cap_s": prescription.time_cap_s,
        },
        "items": [_item_decision(item) for item in prescription.items],
        "issues": list(prescription.issues),
        "calibration_ids": list(prescription.calibration_ids),
        "decisions": _structured(notes),
    }

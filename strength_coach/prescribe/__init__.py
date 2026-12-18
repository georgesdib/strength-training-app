"""Deterministic prescription engine (Day B in v0).

Layering: above `rules` and `store`; below `critique` and `agents`. Nothing here calls a
model -- the LLM layer may only *explain* what this produced.
"""

from strength_coach.prescribe.config import Thresholds
from strength_coach.prescribe.decisions import decision_payload
from strength_coach.prescribe.engine import build_prescription, validate_references
from strength_coach.prescribe.errors import error_code, error_payload
from strength_coach.prescribe.models import Prescription, PrescriptionItem
from strength_coach.prescribe.templates import SessionTemplate, Slot, TemplateError
from strength_coach.prescribe.validity import validate_prescription_output

__all__ = [
    "SessionTemplate",
    "Prescription",
    "PrescriptionItem",
    "Slot",
    "TemplateError",
    "Thresholds",
    "build_prescription",
    "decision_payload",
    "error_code",
    "error_payload",
    "validate_prescription_output",
    "validate_references",
]

"""Stable error codes for the prescription build and result path.

Coded exceptions carry a `code` attribute. The code is the machine interface for telemetry,
fallback decisions and the future sidecar; `str(exc)` remains the human message. Exceptions
without a declared code are classified as `internal`.
"""

from __future__ import annotations

from typing import Any

INTERNAL = "internal"

#: Failure categories for self-contained build errors, keyed by exception class code.
ERROR_CODES = frozenset({
    INTERNAL,
    "input.document",
    "input.invalid",
    "input.dispatch",
    "input.exercise_unknown",
    "input.session_target",
    "input.deload",
    "config.template",
    "config.resolver_policy",
    "config.rule_document",
    "config.undulation",
    "config.schemes",
    "config.injury",
    "config.demands",
    "config.injury_preference",
    "config.document",
    "rules.evidence",
    "pool_generation",
    "assignment_search",
    "prescription_evaluation",
    "final_integrity",
    "schedule.no_session",
    "presentation.summary",
})

RESOLVER_STAGE_CODES = {
    "dispatch": "input.dispatch",
    "pool_generation": "pool_generation",
    "assignment_search": "assignment_search",
    "prescription_evaluation": "prescription_evaluation",
    "final_integrity": "final_integrity",
}


def error_code(exc: BaseException) -> str:
    """The stable code for an exception; unknown failures are `internal`."""
    code = getattr(exc, "code", None)
    return code if isinstance(code, str) and code else INTERNAL


def error_payload(exc: BaseException) -> dict[str, Any]:
    """A compact structured error for a machine boundary."""
    return {"code": error_code(exc), "message": str(exc)}

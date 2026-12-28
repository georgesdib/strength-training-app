"""The exercise set that demand coverage is measured against.

An id outside this set is never selected by the shipped programme, so rating it is not a
priority. The walk lives here rather than in features: features may not import prescribe, and
both the CLI and the report tool need the same answer.
"""

from __future__ import annotations

from strength_coach.prescribe import templates
from strength_coach.utils import exercises


def reachable_ids() -> list[str]:
    """Every canonical id a shipped template collection can select."""
    ids: set[str] = set()
    for session_type in templates.SESSION_TYPES:
        for slot in templates.SessionTemplate.load(session_type).slots:
            # Collection membership is the candidate set; the default is a member.
            ids.update(str(item) for item in slot.members)
            if slot.default_exercise:
                ids.add(slot.default_exercise)
    # Refuse ids the taxonomy does not know: coverage over a typo would hide a real gap.
    known = exercises.taxonomy().entities
    return sorted(item for item in ids if item in known)

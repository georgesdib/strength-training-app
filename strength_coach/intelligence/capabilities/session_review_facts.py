"""Session review facts: one session plus the health fields a review may read.

This is the health-class companion to `get_session_details`. It reuses that capability's
training envelope unchanged and adds the three things a written review needs and the training
envelope deliberately withholds:

* free-text feedback notes (session and workout),
* post-lift form ratings,
* symptoms logged on the session's date, including the ones attributed to the session.

The capability is registered so in-process callers (the web review endpoint, tests, a future
iOS facts route) share one contract. It is marked non-narratable because its envelope routinely
exceeds the generic narrate path's fact budget, and it must never be silently exposed as an MCP
tool: health fields need an explicit consent surface, which the web review endpoint owns.
"""

from __future__ import annotations

import dataclasses
import sqlite3

from strength_coach import history
from strength_coach.intelligence.capabilities.session import (
    SessionRequest,
    session_details,
)
from strength_coach.intelligence.envelope import Envelope, FactBlock, Privacy
from strength_coach.intelligence.errors import IntelligenceError
from strength_coach.intelligence.registry import CAPABILITIES, CapabilitySpec
from strength_coach.intelligence.service import ExecutionContext

CAPABILITY_NAME = "get_session_review_facts"
CAPABILITY_VERSION = "1.0.0"

MODULES = (
    "strength_coach.workout",
    "strength_coach.history",
    "strength_coach.store.queries",
)

SYMPTOM_KEYS = (
    "log_id",
    "logged_on",
    "timing",
    "region",
    "level",
    "settled_within_48h",
    "side",
    "note",
    "attributed_session_id",
    "attributed_exercise_id",
    "onset_on",
    "attribution_confidence",
)

FORM_KEYS = ("exercise_id", "rating", "note")

REVIEW_LIMITATIONS = (
    "Read-only session review facts; no prescription or workout is changed.",
    "Includes free-text notes, form ratings and session-day symptoms. These are the athlete's "
    "own reports, not a clinical assessment, and a review must not give medical advice.",
    "Adherence compares the frozen plan with performed sets; unattributed sets are reported, "
    "not inferred.",
)


def _privacy() -> Privacy:
    return Privacy(
        classification="health",
        excluded_fields=("body measurements",),
        redactions=(),
    )


def _session_id(conn: sqlite3.Connection, request: SessionRequest) -> str:
    if request.session_id is not None:
        return request.session_id
    assert request.workout_id is not None
    row = conn.execute(
        "SELECT session_id FROM session WHERE workout_id = ? "
        "ORDER BY created_at DESC LIMIT 1",
        (request.workout_id,),
    ).fetchone()
    # App-tracked workouts use the workout id as the session id; fall back to it rather than
    # inventing a lookup failure for a session row that was not written separately.
    return str(row[0]) if row is not None else request.workout_id


def _symptoms(conn: sqlite3.Connection, day: str) -> list[dict]:
    rows = conn.execute(
        "SELECT " + ", ".join(SYMPTOM_KEYS) + " FROM symptom_log "
        "WHERE logged_on = ? ORDER BY log_id",
        (day,),
    ).fetchall()
    return [{key: row[key] for key in SYMPTOM_KEYS} for row in rows]


def _health_facts(conn: sqlite3.Connection, session_id: str, day: str) -> dict[str, FactBlock]:
    try:
        detail = history.detail(conn, session_id)
    except ValueError as exc:
        raise IntelligenceError(
            "not_found", "no such session", field="session_id"
        ) from exc
    feedback = detail.get("feedback") or {}
    notes = {
        "session": feedback.get("note") if isinstance(feedback, dict) else None,
        "workout": detail.get("workout_note"),
    }
    forms = [
        {key: item.get(key) for key in FORM_KEYS}
        for item in (detail.get("forms") or ())
        if isinstance(item, dict)
    ]
    symptoms = _symptoms(conn, day)
    return {
        "notes": FactBlock(
            value=notes,
            basis="observed",
            method="strength_coach.history.detail",
        ),
        "form_ratings": FactBlock(
            value=forms,
            basis="observed",
            method="strength_coach.history.detail",
            n=len(forms),
        ),
        "symptoms": FactBlock(
            value=symptoms,
            basis="observed",
            method="strength_coach.history.detail",
            n=len(symptoms),
        ),
    }


def session_review_facts(
    conn: sqlite3.Connection, request: SessionRequest, execution: ExecutionContext
) -> Envelope:
    base = session_details(conn, request, execution)
    session_id = _session_id(conn, request)
    health = _health_facts(conn, session_id, base.as_of)
    facts = dict(base.facts)
    facts.update(health)
    coverage = dict(base.coverage)
    coverage.update(
        {
            "note_blocks": sum(1 for value in (health["notes"].value or {}).values() if value),
            "form_ratings": health["form_ratings"].n or 0,
            "symptoms": health["symptoms"].n or 0,
        }
    )
    return dataclasses.replace(
        base,
        capability=CAPABILITY_NAME,
        version=CAPABILITY_VERSION,
        facts=facts,
        coverage=coverage,
        limitations=base.limitations + REVIEW_LIMITATIONS,
        privacy=_privacy(),
        provenance=execution.provenance(
            capability=CAPABILITY_NAME,
            version=CAPABILITY_VERSION,
            arguments=request.to_mapping(),
            modules=MODULES,
        ),
    )


CAPABILITIES.register(
    CapabilitySpec(
        name=CAPABILITY_NAME,
        version=CAPABILITY_VERSION,
        summary=(
            "Read-only review facts for one completed or imported session: the training "
            "envelope plus free-text notes, form ratings and session-day symptoms."
        ),
        request_type=SessionRequest,
        handler=session_review_facts,
        narratable=False,
    )
)

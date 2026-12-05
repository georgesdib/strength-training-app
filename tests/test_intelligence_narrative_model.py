"""INT-5 narrative: prompt, grounding and failure containment."""

from __future__ import annotations

import json

import pytest

from strength_coach.agents.client import LLMResponse
from strength_coach.intelligence.model import (
    NarrativeBudgetError,
    NarrativeValidationError,
    ensure_daily_budget,
    narrate_envelope,
)


class FakeEnvelope:
    def __init__(self, facts, status="ok"):
        self._payload = {
            "capability": "get_weekly_review",
            "status": status,
            "period": {"start": "2026-11-02", "end": "2026-11-08"},
            "facts": facts,
            "missing": [],
            "limitations": ["Descriptive only."],
            "evidence": [{"id": "ev:1"}],
        }

    def as_dict(self):
        return self._payload


class FakeClient:
    model = "fake-model"

    def __init__(self, text):
        self.text = text
        self.prompts = []

    @property
    def available(self):
        return True

    def complete(self, prompt, *, system=None):
        self.prompts.append(prompt)
        return LLMResponse(text=self.text, model=self.model, tokens=12)


def _answer(headline, observations=("Two sessions completed.",)):
    return json.dumps(
        {"headline": headline, "observations": list(observations), "limitations": []}
    )


def test_grounded_narrative_is_accepted():
    envelope = FakeEnvelope(
        {"activity": {"value": {"completed_sessions": 2, "target_sessions": 3}}}
    )
    client = FakeClient(_answer("Two of three sessions"))
    narrative = narrate_envelope(client, envelope)
    assert narrative.headline == "Two of three sessions"
    assert narrative.tokens == 12
    assert "FACTS" in client.prompts[0]


def test_oversized_facts_are_projected_instead_of_refused():
    """A capability too large to serialise whole is compacted, not refused.

    get_adherence_analysis is ~58k characters on the owner's database against a 48k limit, so
    Explain could not narrate adherence at all before the projection was wired in.
    """
    rows = {f"pattern{index}": {"sets": index, "note": "x" * 400} for index in range(200)}
    envelope = FakeEnvelope({"workouts": rows, "totals": {"sessions": 12}})
    client = FakeClient(_answer("Twelve sessions."))

    narrative = narrate_envelope(client, envelope)

    prompt = client.prompts[0]
    assert narrative.headline == "Twelve sessions."
    assert len(prompt) < 48_000
    assert '"compacted"' in prompt
    assert "totals" in prompt


def test_invented_number_is_a_warning():
    envelope = FakeEnvelope(
        {"activity": {"value": {"completed_sessions": 2, "target_sessions": 3}}}
    )
    client = FakeClient(_answer("9 of three sessions"))
    narrative = narrate_envelope(client, envelope)
    assert narrative.warnings == ("number '9' is not in the facts",)


def test_signed_fact_grounds_the_unsigned_number():
    envelope = FakeEnvelope({"progression": {"value": -5.3}})
    client = FakeClient(_answer("The trend was 5.3 kg."))
    narrative = narrate_envelope(client, envelope)
    assert narrative.headline == "The trend was 5.3 kg."


def test_many_limitations_are_accepted():
    envelope = FakeEnvelope({"activity": {"value": {"completed_sessions": 2}}})
    client = FakeClient(
        json.dumps(
            {
                "headline": "Two sessions",
                "observations": ["Two sessions."],
                "limitations": ["One.", "Two.", "Three.", "Four."],
            }
        )
    )
    narrative = narrate_envelope(client, envelope)
    assert len(narrative.limitations) == 4


def test_estimates_are_parsed_grounded_and_paired():
    envelope = FakeEnvelope({"progression": {"e1rm_kg": 102.5}})
    client = FakeClient(
        json.dumps(
            {
                "headline": "Estimated 110 kg",
                "observations": ["The estimate is 110."],
                "limitations": [],
                "estimates": [
                    {"field": "e1rm_kg", "label": "Bench e1RM", "value": 110, "unit": "kg"}
                ],
            }
        )
    )
    narrative = narrate_envelope(client, envelope)
    assert narrative.warnings == ()
    assert len(narrative.estimates) == 1
    entry = narrative.estimates[0]
    assert entry["field"] == "e1rm_kg"
    assert entry["model"] == "fake-model"
    assert entry["generated_at"].endswith("Z")
    assert entry["authoritative"] == {"value": 102.5, "unit": "kg"}


def test_unknown_estimate_field_becomes_a_free_label():
    envelope = FakeEnvelope({"activity": {"value": 2}})
    client = FakeClient(
        json.dumps(
            {
                "headline": "A projection",
                "observations": ["Projected."],
                "limitations": [],
                "estimates": [{"field": "made_up", "label": "Projected total", "value": 300}],
            }
        )
    )
    narrative = narrate_envelope(client, envelope)
    assert narrative.estimates[0]["field"] is None
    assert narrative.estimates[0]["label"] == "Projected total"
    assert "authoritative" not in narrative.estimates[0]


def test_invalid_estimate_is_dropped_but_the_narrative_survives():
    envelope = FakeEnvelope({"activity": {"value": 2}})
    client = FakeClient(
        json.dumps(
            {
                "headline": "Two sessions",
                "observations": ["Two sessions."],
                "limitations": [],
                "estimates": [{"field": "e1rm_kg", "label": "Bad", "value": "heavy"}],
            }
        )
    )
    narrative = narrate_envelope(client, envelope)
    assert narrative.estimates == ()
    assert narrative.headline == "Two sessions"


def test_non_json_is_rejected():
    client = FakeClient("I think you did well.")
    with pytest.raises(NarrativeValidationError, match="not JSON"):
        narrate_envelope(client, FakeEnvelope({"activity": {"value": 2}}))


def test_unknown_fields_are_rejected():
    client = FakeClient(
        json.dumps(
            {
                "headline": "Two sessions",
                "observations": ["Two sessions."],
                "limitations": [],
                "prescription": "change it",
            }
        )
    )
    with pytest.raises(NarrativeValidationError, match="unknown fields"):
        narrate_envelope(client, FakeEnvelope({"activity": {"value": 2}}))


def test_null_client_is_unavailable():
    class Null:
        model = "null"

        @property
        def available(self):
            return False

        def complete(self, prompt, *, system=None):
            raise AssertionError("must not be called")

    with pytest.raises(Exception, match="no model"):
        narrate_envelope(Null(), FakeEnvelope({"activity": {"value": 2}}))



def test_daily_budget_stops_further_calls():
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE run (started_at TEXT, llm_tokens INTEGER)")
    conn.execute(
        "INSERT INTO run VALUES (datetime('now','localtime'), 150)"
    )
    with pytest.raises(NarrativeBudgetError, match="daily narrative budget"):
        ensure_daily_budget(conn, 150)
    ensure_daily_budget(conn, 0)
    conn.close()

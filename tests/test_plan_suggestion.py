"""LLM plan-suggestion schema validation."""

from __future__ import annotations

import json

import pytest

from strength_coach.intelligence.model.plan_suggestion import (
    PlanSuggestionError,
    parse,
)


def test_parse_accepts_numeric_edits_and_substitution_operations():
    parsed = parse(json.dumps({
        "reply": "Change the accessory work.",
        "operations": [
            {"op": "edit", "plan_item_index": 0, "sets": 4},
            {"op": "substitute", "plan_item_index": 1, "exercise_id": "back_extension"},
        ],
    }))
    assert parsed["reply"] == "Change the accessory work."
    assert [op["op"] for op in parsed["operations"]] == ["edit", "substitute"]


def test_parse_rejects_model_authored_loads_and_unknown_fields():
    with pytest.raises(PlanSuggestionError, match="load_kg"):
        parse(json.dumps({
            "reply": "Heavier.",
            "operations": [{
                "op": "edit", "plan_item_index": 0, "load_kg": 100,
            }],
        }))
    with pytest.raises(PlanSuggestionError, match="not supported"):
        parse(json.dumps({
            "reply": "Remove it.",
            "operations": [{"op": "remove", "plan_item_index": 0}],
        }))
    with pytest.raises(PlanSuggestionError, match="not JSON"):
        parse("not json")

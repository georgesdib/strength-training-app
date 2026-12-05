"""Labelled model estimates: normalization, provenance and authoritative pairing."""

from __future__ import annotations

from strength_coach.intelligence.estimates import normalize, values


def test_normalizes_and_pairs_a_unique_authoritative_value():
    facts = [{"progression": {"e1rm_kg": 102.5}}]
    entries = normalize(
        [{"field": "e1rm_kg", "label": "Bench e1RM", "value": 105, "unit": "kg"}],
        model="fake-model",
        facts=facts,
        generated_at="2026-11-30T12:00:00Z",
    )
    assert entries == [{
        "field": "e1rm_kg",
        "label": "Bench e1RM",
        "value": 105,
        "unit": "kg",
        "basis": None,
        "model": "fake-model",
        "generated_at": "2026-11-30T12:00:00Z",
        "limitations": [],
        "authoritative": {"value": 102.5, "unit": "kg"},
    }]


def test_unknown_field_is_a_free_label_without_authoritative():
    entries = normalize(
        [{"field": "made_up", "label": "Projected total", "value": 300, "unit": "kg"}],
        model="fake-model",
        facts=[{"total": {"value": 290}}],
        generated_at="2026-11-30T12:00:00Z",
    )
    assert entries[0]["field"] is None
    assert entries[0]["label"] == "Projected total"
    assert "authoritative" not in entries[0]


def test_ambiguous_values_do_not_get_an_authoritative_pair():
    facts = [{"items": [{"load_kg": 80}, {"load_kg": 100}]}]
    entries = normalize(
        [{"field": "load_kg", "label": "Load", "value": 90}],
        model="fake-model",
        facts=facts,
        generated_at="2026-11-30T12:00:00Z",
    )
    assert "authoritative" not in entries[0]


def test_readiness_score_pairs_only_when_unique():
    entries = normalize(
        [{"field": "readiness.score", "label": "Readiness", "value": 3}],
        model="fake-model",
        facts=[{"days": [{"score": 3.2}, {"score": 3.2}]}],
        generated_at="2026-11-30T12:00:00Z",
    )
    assert entries[0]["authoritative"] == {"value": 3.2, "unit": None}


def test_numeric_strings_are_accepted_and_invalid_entries_skipped():
    entries = normalize(
        [
            {"field": "e1rm_kg", "label": "One", "value": "105.0"},
            {"field": "e1rm_kg", "label": "Bad", "value": "heavy"},
            "not an object",
        ],
        model="m",
        facts=[],
    )
    assert len(entries) == 1
    assert entries[0]["value"] == 105


def test_limits_and_values():
    entries = normalize(
        [
            {"label": f"e{index}", "value": index}
            for index in range(12)
        ],
        model="m",
        facts=[],
        generated_at="2026-11-30T12:00:00Z",
    )
    assert len(entries) == 8
    assert values(entries) == tuple(range(8))

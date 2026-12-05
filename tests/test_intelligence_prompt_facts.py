"""Prompt projection: per-block budget, declared priority, and the compaction marker."""

from __future__ import annotations

import json
from typing import Any

from intelligence_support import seed_store, service

from strength_coach.agents.client import LLMResponse
from strength_coach.intelligence.model import prompt_facts as module
from strength_coach.intelligence.model.chat import run_chat
from strength_coach.intelligence.model.prompt_facts import (
    FACT_PRIORITY,
    PER_BLOCK_CHARS,
    prompt_facts,
)


def _project(monkeypatch, capability: str, facts: dict[str, Any], **extra: Any) -> dict[str, Any]:
    """Project a synthetic fact set through the real compaction path."""

    def fake(envelope: Any) -> dict[str, Any]:
        return {
            "capability": capability,
            "status": "ok",
            "period": None,
            "facts": facts,
            "missing": [],
            "limitations": [],
            "evidence_ids": [],
            **extra,
        }

    monkeypatch.setattr(module, "narrative_facts", fake)
    return prompt_facts(object())


def test_the_weekly_review_uses_its_whole_budget(monkeypatch):
    """A large key early starved the rest: at 2,400 the review kept activity alone.

    Volume is ~1.5k of a 2,400 budget, so it belongs last; with the order fixed the block fills
    and keeps the sections a question is likely to ask about.
    """
    facts = {
        "activity": {"value": {"sessions": 2, "sets": 33}},
        "volume": {"value": {"pad": "x" * 1500}},
        "adherence": {"value": {"share": 0.68}},
        "sessions": {"value": [{"pad": "y" * 600}]},
        "readiness": {"value": {"direction": "flat"}},
        "progression": {"value": {"change": 1.2}},
        "programme": {"value": {"week": 5}},
    }

    block = _project(monkeypatch, "get_weekly_review", facts)

    assert {"activity", "adherence", "sessions", "readiness"} <= set(block["facts"])
    assert FACT_PRIORITY["get_weekly_review"][-1] == "volume"


def test_low_priority_keys_drop_before_headline_keys(monkeypatch):
    rows = [{"id": f"w{index}", "note": "x" * 200} for index in range(50)]
    facts = {"totals": {"sessions": 12}, "adherence": {"share": 0.9}, "workouts": rows}

    block = _project(monkeypatch, "get_adherence_analysis", facts)

    assert "totals" in block["facts"]
    assert "adherence" in block["facts"]
    # The tail of the row-level array goes before any headline key does.
    assert len(block["facts"].get("workouts", [])) < 50
    assert block["compacted"]["omitted"]["workouts"] > 0
    assert len(json.dumps(block, default=str)) <= PER_BLOCK_CHARS


def test_oversized_array_keeps_a_prefix_and_counts_the_rest(monkeypatch):
    rows = [{"index": index, "pad": "x" * 100} for index in range(100)]

    block = _project(monkeypatch, "get_readiness_history", {"score_series": rows})

    kept = block["facts"]["score_series"]
    assert 0 < len(kept) < 100
    assert block["compacted"]["omitted"]["score_series"] == 100 - len(kept)
    assert kept[0] == rows[0]


def test_a_mapping_loses_its_tail_rather_than_the_whole_key(monkeypatch):
    items = {f"item{index}": {"pad": "x" * 200} for index in range(40)}

    block = _project(monkeypatch, "get_prescription", {"prescription": {"date": "2026-12-05"}, "items": items})

    kept = block["facts"]["items"]
    assert 0 < len(kept) < 40
    assert list(kept) == list(items)[: len(kept)]
    assert block["compacted"]["omitted"]["items"] == 40 - len(kept)


def test_unknown_capability_keeps_insertion_order(monkeypatch):
    rows = [{"index": index, "pad": "x" * 300} for index in range(30)]

    block = _project(monkeypatch, "get_new_thing", {"first": {"a": 1}, "second": rows})

    assert block["facts"]["first"] == {"a": 1}


def test_abstention_strings_and_citations_always_survive(monkeypatch):
    rows = [{"pad": "x" * 200} for _ in range(60)]
    block = _project(
        monkeypatch,
        "get_weekly_review",
        {"volume": rows},
        missing=["no VO2max measurement has been recorded"],
        limitations=["derived from a thin week"],
        evidence_ids=["weekly_review.volume"],
    )

    assert block["missing"] == ["no VO2max measurement has been recorded"]
    assert block["limitations"] == ["derived from a thin week"]
    assert block["evidence_ids"] == ["weekly_review.volume"]


def test_a_small_block_is_untouched(monkeypatch):
    facts = {"totals": {"sessions": 3}}
    block = _project(monkeypatch, "get_adherence_analysis", facts)

    assert block["facts"] == facts
    assert "compacted" not in block


def test_every_dossier_block_fits_the_prompt_budget():
    store = seed_store()
    try:
        client = _CaptureClient()
        run_chat(service(store.connection), client, [{"role": "user", "content": "How was the week?"}])
        facts = client.prompt.split("FACTS:", 1)[1].strip()
        for block in json.loads(facts):
            assert len(json.dumps(block, default=str, ensure_ascii=False)) <= PER_BLOCK_CHARS, block.get(
                "capability"
            )
    finally:
        store.close()


class _CaptureClient:
    model = "fake-chat"

    def complete(self, prompt, *, system=None):
        self.prompt = prompt
        return LLMResponse(text='{"answer": "ok"}', model=self.model, tokens=1)

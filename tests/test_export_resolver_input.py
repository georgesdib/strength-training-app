"""P0 exporter (issue #80): synthetic database in, resolver input document out.

All data here is invented: an in-memory store, a synthetic profile and
synthetic ratings. No real history is read or committed.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from strength_coach.store import db, repositories

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "export_resolver_input_tool", ROOT / "tools" / "export_resolver_input.py"
)
assert SPEC is not None and SPEC.loader is not None
exporter = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(exporter)

FOR_DATE = "2026-11-02"


def _synthetic_store() -> db.Store:
    store = db.Store(":memory:")
    repositories.append_athlete_profile(
        store.connection, effective_from="2026-01-01", max_session_minutes=90
    )
    repositories.append_exercise_suitability(
        store.connection,
        exercise_id="ssb_squat",
        rated_on="2026-10-30",
        can_do=True,
        will_do=True,
        feels_bad=False,
    )
    repositories.append_exercise_suitability(
        store.connection,
        exercise_id="front_squat",
        rated_on="2026-10-30",
        can_do=False,
        will_do=True,
        feels_bad=False,
    )
    return store


def _slot(document: dict, slot_id: str) -> dict:
    return next(slot for slot in document["slots"] if slot["id"] == slot_id)


def test_exports_full_document_for_synthetic_session() -> None:
    store = _synthetic_store()
    try:
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()

    assert document["schema_version"] == 1
    assert document["session"] == {"date": FOR_DATE, "session_type": "squat"}
    # JSON-serialisable exactly as the Rust core will read it.
    json.dumps(document)

    main = _slot(document, "squat_main")
    assert main["role"] == "main"
    assert main["essential"] is True
    assert main["permitted_patterns"] == ["squat"]
    assert main["scheme"]["sets"] >= 1
    candidate_ids = [c["exercise_id"] for c in main["candidates"]]
    assert candidate_ids[0] == "ssb_squat"
    # Raw pool: the cannot-do candidate stays, with the facts that exclude it.
    assert "front_squat" in candidate_ids
    front = next(c for c in main["candidates"] if c["exercise_id"] == "front_squat")
    assert front["suitability"]["can_do"] is False

    ssb = main["candidates"][0]
    assert ssb["pattern"] == "squat"
    assert ssb["family"] == "squat"
    assert ssb["volume_group"] == "squat"
    assert ssb["spinal_cost"] == 0.5
    assert ssb["selection_tax"]["axial"] == 2
    assert ssb["demands"]["axial_spinal"] == "high"
    assert ssb["dwell_count"] == 0
    assert ssb["last_choice_date"] is None
    assert ssb["suitability"] == {"can_do": True, "will_do": True, "feels_bad": False}
    # No synthetic history: the e1RM basis is unknown, never invented.
    assert ssb["e1rm_basis"] is None
    assert ssb["load_increment_kg"] is not None
    assert ssb["equipment"] is None

    # Unrated candidates export as null suitability, distinct from a rating.
    unrated = [c for c in main["candidates"] if c["suitability"] is None]
    assert unrated

    assert document["choose_one_groups"]
    grouped = {alt for g in document["choose_one_groups"] for alt in g["slot_ids"]}
    assert grouped <= {slot["id"] for slot in document["slots"]}

    constraints = document["constraints"]
    assert "squat" in constraints["required_patterns"]
    assert constraints["spinal"] == {"cap": 6.0, "spent": 0.0}
    assert constraints["time_target_minutes"] == 90
    assert constraints["top_set"]["intent"] in ("off", "preferred", "required")
    volume_groups = {row["group"]: row for row in constraints["volume"]["groups"]}
    assert volume_groups["squat"]["done_sets"] == 0.0
    assert volume_groups["squat"]["target_sets"] > 0
    assert (
        constraints["volume"]["band_low_total_sets"]
        < constraints["volume"]["band_high_total_sets"]
    )

    settings = document["settings"]
    assert settings["dwell"]["target"] >= 1
    # Seed is optional: absent unless the caller pins it.
    assert settings["dwell"]["seed"] is None
    assert settings["node_budget"] == exporter.DEFAULT_NODE_BUDGET
    assert settings["role_quality_criteria"]["main"][0] == "specificity"
    assert settings["eligibility"]["unrated_mode"] in ("confirm", "exclude")
    assert settings["warmup"]["percents"]
    assert settings["time"]["set_seconds"] > 0


def test_seed_and_node_budget_are_caller_supplied() -> None:
    store = _synthetic_store()
    try:
        document = exporter.build_document(
            store.connection,
            for_date=FOR_DATE,
            session_type="hinge",
            seed=42,
            node_budget=1234,
        )
    finally:
        store.close()
    assert document["settings"]["dwell"]["seed"] == 42
    assert document["settings"]["node_budget"] == 1234
    assert document["session"]["session_type"] == "hinge"


def test_unknown_session_type_is_rejected() -> None:
    store = _synthetic_store()
    try:
        with pytest.raises(ValueError, match="unknown session type"):
            exporter.build_document(
                store.connection, for_date=FOR_DATE, session_type="cardio"
            )
    finally:
        store.close()


def test_exporter_document_matches_rust_fixture_shape() -> None:
    """Top-level and candidate keys match the committed synthetic fixture,
    which the Rust core parses with deny_unknown_fields."""
    fixture = json.loads(
        (ROOT / "rust" / "fixtures" / "session-input.json").read_text(encoding="utf-8")
    )
    store = _synthetic_store()
    try:
        document = exporter.build_document(
            store.connection, for_date=FOR_DATE, session_type="squat"
        )
    finally:
        store.close()
    assert set(document) == set(fixture)
    assert set(document["constraints"]) == set(fixture["constraints"])
    assert set(document["settings"]) == set(fixture["settings"])
    fixture_candidate = fixture["slots"][1]["candidates"][0]
    exported_candidate = _slot(document, "squat_main")["candidates"][0]
    assert set(exported_candidate) == set(fixture_candidate)
    assert set(_slot(document, "squat_main")) == set(fixture["slots"][1])

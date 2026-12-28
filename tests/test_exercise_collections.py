"""Exercise collections: explicit ordered members, selectors, exact parity (issue #113)."""

from __future__ import annotations

from dataclasses import replace

import pytest
import yaml

from strength_coach.prescribe import generator, templates
from strength_coach.utils import config_io, exercise_collections, exercises, paths


def _doc(collections):
    return {"schema_version": "2.0.0", "collections": collections}


def _entities():
    return exercises.taxonomy().entities


def _patterns():
    doc, _source = config_io.load_yaml("patterns")
    return doc or {}


def test_explicit_ordered_members_are_the_candidate_order() -> None:
    parsed = exercise_collections.parse_collections(_doc({
        "curated": {"role": "accessory", "members": ["plank", "ab_wheel"]},
    }), entities=_entities(), patterns_document=_patterns())
    assert parsed.members("curated") == ("plank", "ab_wheel")
    assert parsed.get("curated").selector is None


def test_pattern_selector_with_session_role_must_match_members_exactly() -> None:
    parsed = exercise_collections.parse_collections(_doc({
        "bench_main": {
            "role": "primary",
            "selector": {"patterns": ["horizontal_push"], "session_role": "primary"},
            "members": ["bench_press", "bench_press_pause"],
        },
    }), entities=_entities(), patterns_document=_patterns())
    assert parsed.members("bench_main") == ("bench_press", "bench_press_pause")
    with pytest.raises(exercise_collections.CollectionError, match="selector"):
        exercise_collections.parse_collections(_doc({
            "bench_main": {
                "role": "primary",
                "selector": {"patterns": ["horizontal_push"], "session_role": "primary"},
                "members": ["bench_press"],
            },
        }), entities=_entities(), patterns_document=_patterns())


def test_family_selector_expansion_is_checked_not_applied() -> None:
    entities = {
        "a": {"pattern": "core_anti_extension"},
        "b": {"pattern": "core_isometric"},
        "c": {"pattern": "squat"},
    }
    patterns = {"schema_version": "1.0.0", "quality_stop_default": "stop", "patterns": {
        "core_anti_extension": {"family": "core", "enabled": True},
        "core_isometric": {"family": "core", "enabled": True},
        "squat": {"family": "squat", "enabled": True},
    }}
    parsed = exercise_collections.parse_collections(_doc({
        "core": {
            "role": "accessory",
            "selector": {"families": ["core"]},
            "members": ["b", "a"],
        },
    }), entities=entities, patterns_document=patterns)
    # Member order is explicit; the selector only validates the set.
    assert parsed.members("core") == ("b", "a")


@pytest.mark.parametrize("collections,match", [
    ({"x": {"role": "accessory", "members": []}}, "must not be empty"),
    ({"x": {"role": "accessory", "members": ["plank", "plank"]}}, "duplicate"),
    ({"x": {"role": "nope", "members": ["plank"]}}, "role must be one of"),
    ({"x": {"role": "accessory", "members": ["not_an_exercise"]}}, "unknown exercise"),
    ({"x": {"role": "accessory", "selector": {"patterns": ["nope"]},
            "members": ["plank"]}}, "unknown pattern"),
    ({"x": {"role": "accessory", "selector": {"families": ["nope"]},
            "members": ["plank"]}}, "unknown family"),
    ({"x": {"role": "primary",
            "selector": {"patterns": ["squat"], "session_role": "main"},
            "members": ["ssb_squat"]}}, "session_role must be one of"),
])
def test_invalid_collections_fail_fast(collections, match) -> None:
    with pytest.raises(exercise_collections.CollectionError, match=match):
        exercise_collections.parse_collections(
            _doc(collections), entities=_entities(), patterns_document=_patterns(),
        )


def test_invalid_taxonomy_session_role_fails() -> None:
    entities = {"plank": {"pattern": "core_isometric", "session_roles": ["main"]}}
    with pytest.raises(exercise_collections.CollectionError, match="session_roles"):
        exercise_collections.parse_collections(
            _doc({"x": {"role": "accessory", "members": ["plank"]}}),
            entities=entities, patterns_document=_patterns(),
        )


def test_shipped_collections_reproduce_stage1_pools() -> None:
    """Exact Stage 1 parity spot-checks: no widening, order preserved."""
    doc = yaml.safe_load(paths.config_dir("catalogue.v1.yaml").read_text())
    parsed = exercise_collections.parse_collections(
        doc, entities=_entities(), patterns_document=_patterns(),
    )
    assert parsed.members("bench_main") == ("bench_press", "bench_press_pause")
    assert parsed.members("hinge_support") == ("sumo_deadlift", "trap_bar_deadlift")
    assert parsed.members("accessory_pull_up") == (
        "pull_up", "lat_pulldown", "close_grip_pulldown",
    )
    assert parsed.members("accessory_split_squat") == (
        "split_squat", "bulgarian_split_squat", "side_lunges",
    )
    assert parsed.members("core_isometric") == ("plank", "side_plank")
    assert parsed.members("accessory_hinge_unilateral") == ("single_leg_db_rdl", "rdl")
    assert parsed.members("accessory_hip_extension") == ("hip_thrust",)
    # Curated deltas stay curated: these were not previously eligible.
    assert "half_kneeling_single_arm_cable_row" not in parsed.members("accessory_row")
    assert "push_press" not in parsed.members("accessory_vertical_press")
    # Default-first effective order is encoded in members, not derived.
    assert parsed.members("squat_main")[:2] == ("ssb_squat", "competition_squat")
    assert parsed.members("squat_support")[:2] == ("competition_squat", "ssb_squat")
    assert parsed.members("bench_support")[:2] == (
        "bench_press_narrow", "bench_press_pause",
    )
    assert len(parsed.members("squat_main")) == 18
    assert len(parsed.members("bench_support")) == 17


def test_session_role_tags_reproduce_primary_support_pools() -> None:
    entities = _entities()
    primary = {eid for eid, e in entities.items() if "primary" in (e.get("session_roles") or [])}
    support = {eid for eid, e in entities.items() if "support" in (e.get("session_roles") or [])}
    assert len(primary) == 27
    assert len(support) == 37
    assert len(primary & support) == 21


def test_default_grants_no_permission_or_order() -> None:
    template = templates.SessionTemplate.load("squat")
    main = template.main_slot
    assert main is not None and main.role == "primary"
    changed = replace(main, default_exercise="competition_squat")
    assert generator._candidate_ids(changed) == main.members
    assert generator._candidate_ids(changed)[0] == "ssb_squat"
    # Main-slot detection is by role even when the default changes.
    changed_template = replace(
        template,
        slots=tuple(changed if slot.id == main.id else slot for slot in template.slots),
    )
    assert changed_template.main_slot is not None
    assert changed_template.main_slot.id == "squat_main"

"""Exercise collections: membership derived from patterns + roles (issue #113)."""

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


def test_membership_is_derived_from_pattern_and_role() -> None:
    parsed = exercise_collections.parse_collections(_doc({
        "bench_main": {"role": "primary", "patterns": ["horizontal_push"]},
        "row": {"role": "accessory", "patterns": ["horizontal_pull"]},
    }), entities=_entities(), patterns_document=_patterns())
    assert parsed.members("bench_main") == ("bench_press", "bench_press_pause")
    # Pattern alone is not enough: the untagged row variant stays out.
    assert "half_kneeling_single_arm_cable_row" not in parsed.members("row")
    assert len(parsed.members("row")) == 7


def test_exercises_are_not_listed_under_a_collection() -> None:
    with pytest.raises(exercise_collections.CollectionError, match="only role and patterns"):
        exercise_collections.parse_collections(_doc({
            "x": {"role": "accessory", "patterns": ["core_isometric"],
                  "members": ["plank"]},
        }), entities=_entities(), patterns_document=_patterns())
    with pytest.raises(exercise_collections.CollectionError, match="only role and patterns"):
        exercise_collections.parse_collections(_doc({
            "x": {"role": "accessory",
                  "selector": {"patterns": ["core_isometric"]}},
        }), entities=_entities(), patterns_document=_patterns())


def test_derived_order_is_pattern_order_then_exercise_id() -> None:
    entities = {
        "b": {"pattern": "core_isometric", "session_roles": ["accessory"]},
        "a": {"pattern": "core_anti_extension", "session_roles": ["accessory"]},
        "c": {"pattern": "core_isometric", "session_roles": ["accessory"]},
        "d": {"pattern": "core_isometric"},
    }
    patterns = {"schema_version": "1.0.0", "quality_stop_default": "stop", "patterns": {
        "core_anti_extension": {"family": "core", "enabled": True},
        "core_isometric": {"family": "core", "enabled": True},
    }}
    parsed = exercise_collections.parse_collections(_doc({
        "core": {"role": "accessory",
                 "patterns": ["core_isometric", "core_anti_extension"]},
    }), entities=entities, patterns_document=patterns)
    assert parsed.members("core") == ("b", "c", "a")


@pytest.mark.parametrize("collections,match", [
    ({"x": {"role": "accessory", "patterns": []}}, "must list patterns"),
    ({"x": {"role": "accessory",
            "patterns": ["core_isometric", "core_isometric"]}}, "duplicate"),
    ({"x": {"role": "nope", "patterns": ["core_isometric"]}}, "role must be one of"),
    ({"x": {"role": "accessory", "patterns": ["nope"]}}, "unknown pattern"),
    ({"x": {"role": "primary", "patterns": ["core_isometric"]}}, "match no exercise"),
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
            _doc({"x": {"role": "accessory", "patterns": ["core_isometric"]}}),
            entities=entities, patterns_document=_patterns(),
        )


def test_shipped_collections_derive_stage1_pools() -> None:
    """Stage 1 pool sets reproduced by derivation; order is canonical."""
    doc = yaml.safe_load(paths.config_dir("catalogue.v1.yaml").read_text())
    for spec in doc["collections"].values():
        assert set(spec) == {"role", "patterns"}
    parsed = exercise_collections.parse_collections(
        doc, entities=_entities(), patterns_document=_patterns(),
    )
    assert set(parsed.members("bench_main")) == {"bench_press", "bench_press_pause"}
    assert set(parsed.members("hinge_support")) == {"sumo_deadlift", "trap_bar_deadlift"}
    assert set(parsed.members("accessory_pull_up")) == {
        "pull_up", "lat_pulldown", "close_grip_pulldown",
    }
    assert set(parsed.members("accessory_hinge_unilateral")) == {
        "single_leg_db_rdl", "rdl",
    }
    assert parsed.members("accessory_hip_extension") == ("hip_thrust",)
    # Previously ineligible variants stay out: they carry no accessory tag.
    assert "half_kneeling_single_arm_cable_row" not in parsed.members("accessory_row")
    assert "push_press" not in parsed.members("accessory_vertical_press")
    assert "depth_jumps" not in parsed.members("power_jump")
    assert set(parsed.members("power_jump")) == {"box_jump", "broad_jump"}
    assert parsed.members("power_throw") == ("medicine_ball_chest_pass",)
    assert len(parsed.members("squat_main")) == 18
    assert parsed.members("squat_main") == parsed.members("squat_support")
    assert len(parsed.members("bench_support")) == 17


def test_session_role_tags_reproduce_pools() -> None:
    entities = _entities()
    counts = {
        role: sum(
            1 for e in entities.values() if role in (e.get("session_roles") or [])
        )
        for role in exercise_collections.SESSION_ROLES
    }
    assert counts == {"primary": 27, "support": 37, "accessory": 69, "power": 3}


def test_default_grants_no_permission_or_order() -> None:
    template = templates.SessionTemplate.load("squat")
    main = template.main_slot
    assert main is not None and main.role == "primary"
    changed = replace(main, default_exercise="competition_squat")
    assert generator._candidate_ids(changed) == main.members
    # Main-slot detection is by role even when the default changes.
    changed_template = replace(
        template,
        slots=tuple(changed if slot.id == main.id else slot for slot in template.slots),
    )
    assert changed_template.main_slot is not None
    assert changed_template.main_slot.id == "squat_main"

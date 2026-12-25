"""choose_one groups, reachability and DUP-on-alternative (issue #72 PR3)."""

from __future__ import annotations

import pytest

from strength_coach.prescribe import evaluator, pattern_admin, schemes, templates
from strength_coach.utils import pattern_registry


def test_shipped_groups() -> None:
    for session in templates.SESSION_TYPES:
        template = templates.SessionTemplate.load(session)
        groups = dict(template.choose_one)
        assert "accessory_optional" in groups
        if session == "hinge":
            assert "core" not in groups
        else:
            assert groups["core"][0] == "core_anti_extension"
            assert "core_flexion" in groups["core"]


def test_every_pattern_reachable() -> None:
    state = pattern_admin.state()
    assert state["unreachable"] == []
    assert len(state["patterns"]) == 34


def test_group_validation() -> None:
    body = __import__("pathlib").Path("config/templates/session-types.v1.yaml").read_text(encoding="utf-8")
    bad = body.replace(
        "core: [core_anti_extension, core_isometric,",
        "core: [core_anti_extension, nope_slot,", 1,
    )
    with pytest.raises(templates.TemplateError, match="unknown slot"):
        templates.SessionTemplate.from_document("squat", bad)
    bad = body.replace(
        "accessory_optional: [accessory_arms,",
        "accessory_optional: [core_anti_extension,", 1,
    )
    with pytest.raises(templates.TemplateError, match="more than one"):
        templates.SessionTemplate.from_document("squat", bad)


def test_evaluator_requires_exactly_one_alternative() -> None:
    template = templates.SessionTemplate.load("squat")
    pools = {slot.id: slot.exercises for slot in template.slots}
    grouped = {alt for _g, alts in template.choose_one for alt in alts}
    assignment = {
        slot.id: slot.exercises[0]
        for slot in template.slots if slot.id not in grouped
    }
    assignment["core_anti_extension"] = "ab_wheel"
    assignment["accessory_arms"] = pools["accessory_arms"][0]
    validated = evaluator.validate_assignment(template, assignment, pools)
    assert len(validated) == len(assignment)
    both = dict(assignment, core_flexion="hanging_leg_raise")
    with pytest.raises(ValueError, match="choose_one"):
        evaluator.validate_assignment(template, both, pools)
    concrete = evaluator.assignment_template(template, assignment, pools)
    assert [slot.id for slot in concrete.slots] == list(assignment)


def test_dup_accessory_scheme_applies_to_chosen_alternative() -> None:
    """DUP overrides by essential layer; chosen alternatives are accessory layer."""
    template = templates.SessionTemplate.load("squat")
    chosen = next(s for s in template.slots if s.id == "core_isometric")
    assert chosen.essential is False
    scheme_set = schemes.Schemes.load()
    assert scheme_set.applicable(
        "accessory", exercise_id="plank", essential=chosen.essential
    )
    assert (scheme_set.get("accessory").reps_low, scheme_set.get("accessory").reps_high) == (8, 12)


def test_registry_families_cover_reachability() -> None:
    registry = pattern_registry.PatternRegistry.load()
    assert set(registry.entries) == set(pattern_admin.reachable_patterns())

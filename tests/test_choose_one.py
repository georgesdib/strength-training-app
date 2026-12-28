"""choose_one groups, reachability and DUP-on-alternative (issue #72 PR3)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from strength_coach.prescribe import (
    evaluator,
    generator,
    pattern_admin,
    resolver,
    schemes,
    templates,
)
from strength_coach.prescribe.models import Prescription
from strength_coach.utils import exercises, pattern_registry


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
    pools = {slot.id: slot.members for slot in template.slots}
    grouped = {alt for _g, alts in template.choose_one for alt in alts}
    assignment = {
        slot.id: slot.default_exercise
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


def test_assignment_pattern_sets_count_only_chosen_group_alternative() -> None:
    """Unchosen choose_one alternatives must not cover required patterns."""
    template = templates.SessionTemplate.load("squat")
    taxonomy = exercises.taxonomy().entities
    selected = {
        slot.id: slot.default_exercise
        for slot in template.slots if template.group_of(slot.id) is None
    }
    chosen = next(slot for slot in template.slots if slot.id == "core_isometric")
    selected[chosen.id] = chosen.default_exercise
    totals = generator._assignment_pattern_sets(template, selected, taxonomy)
    assert totals["core"] == chosen.sets


def test_resolver_pool_warnings_reach_prescription_warnings() -> None:
    prescription = Prescription(
        for_date="2026-11-01",
        session_type="squat",
        fallback_level="full",
        rule_document_version="test",
        items=(),
    )
    result = resolver._apply_resolver_notes(
        prescription=prescription,
        modification_note=None,
        shape=None,
        requested_inputs=SimpleNamespace(top_set_intent=None),
        metadata={
            "pool_warnings": [
                "slot x: skipped; every permitted pattern is disabled"
            ]
        },
    )
    assert "slot x: skipped; every permitted pattern is disabled" in result.warnings


def test_registry_patterns_cover_reachability() -> None:
    registry = pattern_registry.PatternRegistry.load()
    assert set(registry.entries) == set(pattern_admin.reachable_patterns())

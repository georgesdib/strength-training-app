"""Step 3 top-set/back-off model and pure planner."""

from __future__ import annotations

import pytest

from strength_coach import settings_registry
from strength_coach.prescribe import top_set
from strength_coach.prescribe.models import PrescriptionItem
from strength_coach.prescribe.resolver_settings import ResolverSettings


def _settings(**overrides) -> ResolverSettings:
    values = dict(settings_registry.snapshot().values)
    values.update(overrides)
    return ResolverSettings.from_values(values)


def _item(**overrides) -> PrescriptionItem:
    values = {
        "order_index": 1,
        "exercise_id": "ssb_squat",
        "sets": 4,
        "reps_low": 5,
        "reps_high": 5,
        "load_kg": 100.0,
        "load_basis": "external",
        "rounding_increment_kg": 2.5,
        "rir_target": 2,
        "rest_s": 180,
        "essential": True,
        "e1rm_kg": 130.0,
    }
    values.update(overrides)
    return PrescriptionItem(**values)


def test_top_set_plan_preserves_total_sets_and_backoff_fraction() -> None:
    item = _item()
    plan = top_set.plan_top_set(
        item,
        settings=_settings(),
        eligible_lifts=("ssb_squat",),
        primary_exercise="ssb_squat",
        scheme="maximal",
        competition_date=None,
        for_date="2026-11-01",
        deload=False,
        intent="required",
    )
    assert plan.applied is True
    assert plan.top_set_rir == 1
    assert [group.role for group in plan.groups] == ["top_set", "back_off"]
    assert plan.groups[0].sets == 1
    assert plan.groups[1].sets == 3
    assert plan.groups[0].sets + plan.groups[1].sets == item.sets
    applied = top_set.apply_plan(item, plan)
    assert applied.sets == item.sets
    assert sum(group.sets for group in applied.set_groups) == applied.sets
    assert plan.groups[0].load_kg > plan.groups[1].load_kg
    assert plan.groups[1].percent_of_top == pytest.approx(0.85)


def test_off_intent_is_not_applicable() -> None:
    plan = top_set.plan_top_set(
        _item(),
        settings=_settings(),
        eligible_lifts=("ssb_squat",),
        primary_exercise="ssb_squat",
        scheme="strength",
        competition_date=None,
        for_date="2026-11-01",
        deload=False,
        intent="off",
    )
    assert plan.applied is False
    assert plan.status == "not_applicable"
    assert plan.reason_code == "intent_off"


def test_top_set_rir_and_competition_windows() -> None:
    settings = _settings()
    assert top_set.resolved_top_set_rir(
        scheme="maximal", window="none", settings=settings
    )[0] == 1
    assert top_set.resolved_top_set_rir(
        scheme="strength", window="none", settings=settings
    )[0] == 2
    assert top_set.resolved_top_set_rir(
        scheme="off", window="none", settings=settings
    )[0] == 2
    assert top_set.resolved_top_set_rir(
        scheme="strength", window="peak", settings=settings
    )[0] == 1
    assert top_set.resolved_top_set_rir(
        scheme="strength", window="taper", settings=settings
    )[0] is None
    assert top_set.competition_window("2026-11-10", "2026-11-08", settings) == "taper"
    assert top_set.competition_window("2026-11-20", "2026-11-08", settings) == "peak"
    assert top_set.competition_window("2026-10-01", "2026-11-08", settings) == "none"


def test_top_set_falls_back_when_resolved_rir_is_too_high() -> None:
    settings = _settings(
        **{
            "resolver.top_set.mode": "preferred",
            "resolver.top_set.rir_by_main_scheme.maximal": 3,
        }
    )
    plan = top_set.plan_top_set(
        _item(),
        settings=settings,
        eligible_lifts=("ssb_squat",),
        primary_exercise="ssb_squat",
        scheme="maximal",
        competition_date=None,
        for_date="2026-11-01",
        deload=False,
        intent="required",
    )
    assert plan.applied is False
    assert plan.status == "unsatisfied"
    assert plan.reason_code == "outside_policy"
    assert "RIR ceiling" in plan.reason


def test_readiness_step_is_absorbed_by_the_ceiling() -> None:
    # 56% readiness plus a bad-sleep floor is one RIR step: the top set stays the hardest set
    # at the ceiling and the back-offs take the raised RIR (DEC-RESOLVER-14).
    plan = top_set.plan_top_set(
        _item(rir_target=3),
        settings=_settings(),
        eligible_lifts=("ssb_squat",),
        primary_exercise="ssb_squat",
        scheme="strength",
        competition_date=None,
        for_date="2026-11-01",
        deload=False,
        intent="required",
        adjustment_bump=1,
    )
    assert plan.applied is True
    assert plan.top_set_rir == 2
    assert [group.role for group in plan.groups] == ["top_set", "back_off"]
    assert plan.groups[0].rir_target == 2
    assert plan.groups[1].rir_target == 3
    assert plan.groups[0].load_kg > plan.groups[1].load_kg
    assert "absorbed by the ceiling" in plan.reason


def test_two_step_readiness_drop_uses_straight_sets() -> None:
    plan = top_set.plan_top_set(
        _item(rir_target=4),
        settings=_settings(),
        eligible_lifts=("ssb_squat",),
        primary_exercise="ssb_squat",
        scheme="strength",
        competition_date=None,
        for_date="2026-11-01",
        deload=False,
        intent="required",
        adjustment_bump=2,
    )
    assert plan.applied is False
    assert plan.status == "not_applicable"
    assert plan.reason_code == "blocked_by_design"
    assert "2 steps" in plan.reason


def test_absorbed_bump_limit_is_supplied_yaml_policy() -> None:
    # DEC-RESOLVER-14: the limit comes from
    # resolver.top_set.max_absorbed_rir_bump (default 1), not a
    # compiled constant. Supplying 2 absorbs a two-step bump;
    # supplying 0 withholds structure on a one-step bump.
    plan = top_set.plan_top_set(
        _item(rir_target=4),
        settings=_settings(**{"resolver.top_set.max_absorbed_rir_bump": 2}),
        eligible_lifts=("ssb_squat",),
        primary_exercise="ssb_squat",
        scheme="strength",
        competition_date=None,
        for_date="2026-11-01",
        deload=False,
        intent="required",
        adjustment_bump=2,
    )
    assert plan.applied is True
    plan = top_set.plan_top_set(
        _item(rir_target=3),
        settings=_settings(**{"resolver.top_set.max_absorbed_rir_bump": 0}),
        eligible_lifts=("ssb_squat",),
        primary_exercise="ssb_squat",
        scheme="strength",
        competition_date=None,
        for_date="2026-11-01",
        deload=False,
        intent="required",
        adjustment_bump=1,
    )
    assert plan.applied is False
    assert plan.reason_code == "blocked_by_design"


def test_non_readiness_caution_keeps_the_straight_set_fallback() -> None:
    plan = top_set.plan_top_set(
        _item(rir_target=3),
        settings=_settings(),
        eligible_lifts=("ssb_squat",),
        primary_exercise="ssb_squat",
        scheme="strength",
        competition_date=None,
        for_date="2026-11-01",
        deload=False,
        intent="required",
        adjustment_bump=1,
        blocked_reason="back flare held the primary lift; straight sets",
    )
    assert plan.applied is False
    assert plan.status == "not_applicable"
    assert plan.reason_code == "blocked_by_design"
    assert "back flare" in plan.reason


def test_top_set_is_disabled_on_deload_and_for_ineligible_lifts() -> None:
    settings = _settings()
    deload = top_set.plan_top_set(
        _item(),
        settings=settings,
        eligible_lifts=("ssb_squat",),
        primary_exercise="ssb_squat",
        scheme="strength",
        competition_date=None,
        for_date="2026-11-01",
        deload=True,
        intent="required",
    )
    ineligible = top_set.plan_top_set(
        _item(essential=False),
        settings=settings,
        eligible_lifts=("ssb_squat",),
        primary_exercise="ssb_squat",
        scheme="strength",
        competition_date=None,
        for_date="2026-11-01",
        deload=False,
        intent="required",
    )
    assert deload.applied is False
    assert deload.status == "not_applicable"
    assert deload.reason_code == "blocked_by_design"
    assert "deload" in deload.reason
    assert ineligible.applied is False
    assert ineligible.status == "unsatisfied"
    assert ineligible.reason_code == "not_eligible"


def test_apply_plan_uses_backoff_load_as_the_working_summary() -> None:
    plan = top_set.plan_top_set(
        _item(),
        settings=_settings(),
        eligible_lifts=("ssb_squat",),
        primary_exercise="ssb_squat",
        scheme="strength",
        competition_date=None,
        for_date="2026-11-01",
        deload=False,
        intent="required",
    )
    applied = top_set.apply_plan(_item(), plan)
    assert applied.load_kg == plan.backoff_load
    assert applied.set_groups == plan.groups

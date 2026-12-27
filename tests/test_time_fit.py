"""MOD-TIME-001: fit the required session target without removing main lifts."""

from __future__ import annotations

import pytest

from strength_coach.prescribe import time_fit
from strength_coach.prescribe.minimum_session import MinimumSessionConfig
from strength_coach.prescribe.models import PrescriptionItem
from strength_coach.store import db


def _item(index, exercise, sets, *, essential, rest=90, load=100):
    return PrescriptionItem(
        order_index=index, exercise_id=exercise, sets=sets, reps_low=5, reps_high=5,
        load_kg=load, load_basis="external", rounding_increment_kg=2.5, rir_target=2,
        rest_s=rest, essential=essential,
    )


def _items():
    return (
        _item(0, "main_lift", 5, essential=True, rest=180),
        _item(1, "accessory_a", 3, essential=False),
        _item(2, "accessory_b", 3, essential=False),
    )


def test_accessory_work_is_reduced_before_main_lift_sets():
    cfg = MinimumSessionConfig.load()
    result = time_fit.apply(_items(), target_minutes=20, config=cfg)
    main = next(item for item in result["items"] if item.essential)
    assert main.sets == 5
    assert result["status"] == "applied"
    assert result["applied"] is True
    assert result["target_met"] is True
    assert result["trimmed_accessory_sets"] > 0
    assert result["trimmed_essential_sets"] == 0
    assert result["after_minutes"] <= 20


def test_main_lift_sets_reach_the_floor_but_the_exercise_is_kept():
    cfg = MinimumSessionConfig.load()
    result = time_fit.apply(_items(), target_minutes=10, config=cfg)
    main = next(item for item in result["items"] if item.essential)
    assert main.sets == 2
    assert result["trimmed_essential_sets"] > 0
    assert result["main_lifts_preserved"] is True
    assert result["main_lift_sets_reduced"] is True
    assert result["after_minutes"] <= 10


def test_floors_can_leave_a_partial_result():
    cfg = MinimumSessionConfig.load()
    result = time_fit.apply(_items(), target_minutes=1, config=cfg)
    main = next(item for item in result["items"] if item.essential)
    assert main.sets == 2
    assert result["status"] == "partial"
    # Trimming did happen; the target could not be reached. The two are now separate.
    assert result["applied"] is True
    assert result["target_met"] is False
    assert result["after_minutes"] > 1


def test_already_within_is_a_noop():
    result = time_fit.apply(_items(), target_minutes=120)
    assert result["status"] == "already_within"
    assert result["applied"] is False
    assert result["target_met"] is True
    assert [item.sets for item in result["items"]] == [5, 3, 3]


def test_a_lone_accessory_is_not_removed():
    result = time_fit.apply(
        (_item(0, "only_accessory", 3, essential=False),), target_minutes=1
    )
    assert len(result["items"]) == 1
    assert result["items"][0].sets == 1
    assert result["status"] == "partial"


def test_unexecutable_items_are_refused():
    result = time_fit.apply(
        (_item(0, "main_lift", 5, essential=True, load=None),), target_minutes=10
    )
    assert result["status"] == "unavailable"
    assert result["applied"] is False
    assert result["target_met"] is False


@pytest.mark.real_session_target
def test_a_null_profile_target_fails():
    with db.Store(":memory:") as store:
        store.connection.execute(
            "INSERT INTO athlete_profile "
            "(effective_from, sessions_per_week_target, max_session_minutes) "
            "VALUES ('2030-01-01', 3, NULL)"
        )
        with pytest.raises(time_fit.SessionTargetRequired):
            time_fit.required_target(store.connection, "2030-01-01")


@pytest.mark.real_session_target
def test_build_refuses_a_null_profile_target():
    from strength_coach.prescribe import build_prescription

    with db.Store(":memory:") as store:
        store.connection.execute(
            "INSERT INTO athlete_profile "
            "(effective_from, sessions_per_week_target, max_session_minutes) "
            "VALUES ('2030-01-01', 3, NULL)"
        )
        with pytest.raises(time_fit.SessionTargetRequired):
            build_prescription(store.connection, for_date="2030-01-01")


def test_load_and_rir_are_unchanged():
    before = _items()
    result = time_fit.apply(before, target_minutes=10)
    for item in result["items"]:
        original = next(row for row in before if row.exercise_id == item.exercise_id)
        assert item.load_kg == original.load_kg
        assert item.rir_target == original.rir_target
        assert item.reps_low == original.reps_low
        assert item.reps_high == original.reps_high
        assert item.rest_s == original.rest_s

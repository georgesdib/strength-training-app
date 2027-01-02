"""W9: every high-fatigue entity has an explicit cost, and the cap is visible."""

from __future__ import annotations

import pytest
from test_prescribe import BASE_HISTORY, store_with

from strength_coach.prescribe import build_prescription
from strength_coach.utils import exercises


def test_every_high_fatigue_entity_has_an_explicit_cost():
    entities = exercises.taxonomy().entities
    missing = [
        key for key, value in entities.items()
        if value.get("high_fatigue_spinal") and value.get("spinal_cost") is None
    ]
    assert missing == []


def test_single_leg_rdl_is_explicitly_not_counted():
    entity = exercises.taxonomy().entities["single_leg_db_rdl"]
    assert entity.get("high_fatigue_spinal") is False
    assert entity.get("spinal_cost") == 0


def test_competition_squat_counts_as_one_exposure():
    entity = exercises.taxonomy().entities["competition_squat"]
    assert entity.get("high_fatigue_spinal") is True
    assert entity.get("spinal_cost") == 1


@pytest.mark.python_paths
def test_bench_hinge_uses_sumo_deadlift():
    with store_with(BASE_HISTORY) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-15", session_type="bench_hinge",
        )
    assert "sumo_deadlift" in {item.exercise_id for item in prescription.items}


def test_prescription_exposes_spinal_cap_headroom():
    with store_with(BASE_HISTORY) as store:
        prescription = build_prescription(
            store.connection, for_date="2024-01-15", session_type="hinge",
        )
    spinal = prescription.notes["spinal_cap"]
    assert spinal["cap"] == 6
    assert spinal["cost"] >= 0
    assert "headroom" in spinal
    assert "at_cap" in spinal


def test_validate_renders_spinal_cap_issue_from_core_week(monkeypatch):
    """Issue #153: with core facts, validation names the core's
    over-cap week and never runs the Python week derivation."""
    import pandas as pd

    from strength_coach.prescribe import engine
    from strength_coach.prescribe.models import PrescriptionItem
    from strength_coach.prescribe.rust_prescriber import SpinalWeek
    from strength_coach.rules import RuleContext
    from strength_coach.rules.loader import load_document

    monkeypatch.setattr(
        engine, "_week_spinal",
        lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("Python _week_spinal ran with core facts")
        ),
    )
    item = PrescriptionItem(
        order_index=0, exercise_id="trap_bar_deadlift", sets=3,
        reps_low=5, reps_high=5, load_kg=150.0, load_basis="e1rm",
        rounding_increment_kg=2.5, rir_target=2, rest_s=180, essential=True,
    )
    context = RuleContext(
        sets=pd.DataFrame(), sessions=pd.DataFrame(), entities={},
    )
    issues = engine.validate_prescription(
        (item,), context, load_document(), "hinge", "2024-01-15",
        core_spinal_week=SpinalWeek(
            week="2024-W03", cost=7.5, cap=6.0,
            mix=(("trap_bar_deadlift", 2), ("sumo_deadlift", 1)),
        ),
    )
    assert issues == [
        "SPINAL_CAP:2024-W03:cost 7.5 exceeds cap 6 "
        "(sumo_deadlift x1, trap_bar_deadlift x2)"
    ]
    # Within cap: no issue, still no Python derivation.
    issues = engine.validate_prescription(
        (item,), context, load_document(), "hinge", "2024-01-15",
        core_spinal_week=SpinalWeek(
            week="2024-W03", cost=6.0, cap=6.0, mix=(("trap_bar_deadlift", 1),),
        ),
    )
    assert issues == []

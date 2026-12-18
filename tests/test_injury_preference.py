"""Injury-aware selection preference: regional load and top-set override."""

from __future__ import annotations

from dataclasses import replace

import pytest

from strength_coach.features import injury_preference
from strength_coach.prescribe import evaluator
from strength_coach.prescribe.models import Prescription, PrescriptionItem


def _item(exercise_id: str, sets: int = 4) -> PrescriptionItem:
    return PrescriptionItem(
        order_index=0,
        exercise_id=exercise_id,
        sets=sets,
        reps_low=3,
        reps_high=5,
        load_kg=100.0,
        load_basis="external",
        rounding_increment_kg=0.5,
        rir_target=2,
        rest_s=180,
        essential=True,
        e1rm_kg=120.0,
    )


def _prescription(*items: PrescriptionItem, active: tuple[str, ...] = ("low_back",)) -> Prescription:
    linked = {
        "low_back": [
            "ssb_squat", "belt_squat", "competition_squat", "deep_squat", "hack_squat",
        ],
        "knee": ["ssb_squat", "belt_squat", "hack_squat"],
    }
    regions = {
        region: {
            "status": "active" if region in active else "monitoring",
            "latest_level": 1 if region in active else 0,
            "linked_exercises": linked.get(region, []),
        }
        for region in ("low_back", "knee")
    }
    return Prescription(
        for_date="2026-12-12",
        session_type="squat",
        fallback_level="full",
        rule_document_version="1.0.0",
        items=tuple(items),
        notes={"injury_signal": {"regions": regions}},
    )


def test_belt_squat_loads_the_low_back_less_than_ssb() -> None:
    belt = injury_preference.regional_load(_prescription(_item("belt_squat")))
    ssb = injury_preference.regional_load(_prescription(_item("ssb_squat")))
    assert belt.active and ssb.active
    assert belt.region == ssb.region == "low_back"
    assert belt.load < ssb.load
    assert belt.load == pytest.approx(0.166667, abs=1e-5)
    assert ssb.load == pytest.approx(1.0)


def test_no_active_region_returns_zero() -> None:
    load = injury_preference.regional_load(
        _prescription(_item("ssb_squat"), active=())
    )
    assert load.active is False
    assert load.as_dict()["load"] == 0.0


def test_unknown_demand_is_neutral() -> None:
    from pathlib import Path

    from strength_coach.features import demands

    empty = demands.DemandCatalogue({}, {}, "", "", Path())
    load = injury_preference.regional_load(
        _prescription(_item("deep_squat")), catalogue=empty
    )
    assert load.active
    # low_back weights: axial 1.0 and trunk 0.5; unknown is 0.5 for both.
    assert load.load == pytest.approx(0.5)


def test_the_highest_active_region_is_reported() -> None:
    # Hack squat: low axial/trunk for the back, high local demand for the knee.
    prescription = _prescription(_item("hack_squat"), active=("low_back", "knee"))
    load = injury_preference.regional_load(prescription)
    assert load.region == "knee"
    assert set(load.by_region) == {"knee"}
    assert load.by_region["knee"] > 0


def test_every_injury_region_has_a_mapping() -> None:
    from strength_coach.features import injury_signal

    config = injury_preference.InjuryPreferenceConfig.load()
    assert set(config.regions) == set(injury_signal.InjuryConfig.load().regions)


def test_config_refuses_an_unmapped_region(tmp_path) -> None:
    source = tmp_path / "preference.yaml"
    source.write_text(
        "schema_version: '1.0.0'\nreviewed_on: '2026-12-12'\n"
        "levels: {high: 1.0, moderate: 0.5, low: 0.0, unknown: 0.5}\n"
        "regions: {low_back: {axial_spinal: 1.0}}\n",
        encoding="utf-8",
    )
    with pytest.raises(injury_preference.InjuryPreferenceError, match="no preference"):
        injury_preference.InjuryPreferenceConfig.load(source)


def test_exercise_risk_ranks_belt_squat_below_ssb() -> None:
    signal = _prescription(_item("ssb_squat")).notes["injury_signal"]
    risks = injury_preference.exercise_risk(
        ["ssb_squat", "belt_squat"], signal=signal
    )
    assert risks["belt_squat"][0] < risks["ssb_squat"][0]
    assert risks["ssb_squat"][1] == "low_back"


def test_safety_override_rewrites_only_outside_policy() -> None:
    load = injury_preference.InjuryLoad(0.3, "low_back", {"low_back": 0.3})
    top_set = {
        "status": "unsatisfied",
        "reason_code": "outside_policy",
        "reason": "lift is not top-set eligible in the resolver policy",
    }
    prescription = _prescription(_item("belt_squat"))
    prescription = replace(prescription, notes={**prescription.notes, "top_set": top_set})
    changed, region = evaluator._safety_top_set(
        prescription,
        load,
        eligible_lifts=("ssb_squat",),
        primary_exercise="belt_squat",
    )
    assert region == "low_back"
    assert changed.notes["top_set"]["status"] == "fallback"
    assert changed.notes["top_set"]["reason_code"] == "safety_override"

    other = replace(
        prescription,
        notes={
            **prescription.notes,
            "top_set": {**top_set, "reason_code": "no_usable_load"},
        },
    )
    unchanged, region = evaluator._safety_top_set(
        other,
        load,
        eligible_lifts=("ssb_squat",),
        primary_exercise="belt_squat",
    )
    assert region is None
    assert unchanged.notes["top_set"]["status"] == "unsatisfied"


def test_score_penalty_is_positive_and_transparent() -> None:
    components = evaluator.EvaluationComponents(
        executable=True,
        issues=0,
        unknown_loads=0,
        volume_error=0.0,
        spinal_over_cap=False,
        spinal_headroom=0.0,
        time_over_planned=False,
        time_over_minutes=0.0,
        warnings=0,
        injury_load=0.25,
        injury_region="low_back",
    )
    score, reasons = evaluator.score_components(components)
    assert score == pytest.approx(evaluator.INJURY_LOAD_WEIGHT * 0.25)
    assert any("low_back load" in reason for reason in reasons)

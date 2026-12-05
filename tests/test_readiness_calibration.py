"""Readiness calibration groups movement-pattern variants into their base family."""

from __future__ import annotations

from strength_coach.features import readiness_calibration
from strength_coach.utils import exercises

# `_features` returns five readiness fields, then sets_7d, tonnage_7d, sets_28d, tonnage_28d,
# days_since and last_load. These tests read the set counts.
SETS_7D = 5
SETS_28D = 7


def _row(day: str, pattern: str, load: float = 100.0, reps: int = 5) -> dict:
    return {
        "date": day,
        "pattern": pattern,
        "family": exercises.pattern_family(pattern),
        "sets": 1,
        "tonnage": load * reps,
        "load": load,
    }


def test_pattern_family_normalises_each_variant_suffix():
    assert exercises.pattern_family("squat_unilateral") == "squat"
    assert exercises.pattern_family("hinge_ballistic") == "hinge"
    assert exercises.pattern_family("hinge_unilateral") == "hinge"
    assert exercises.pattern_family("horizontal_push_bw") == "horizontal_push"
    assert exercises.pattern_family("horizontal_push") == "horizontal_push"
    assert exercises.pattern_family(None) is None


def test_pattern_family_keeps_different_movements_separate():
    assert exercises.pattern_family("squat") != exercises.pattern_family("hinge")
    assert exercises.pattern_family("horizontal_push") != exercises.pattern_family("vertical_push")


def test_calibration_features_include_variant_sets():
    sets = [
        _row("2026-11-05", "squat_unilateral", load=60),
        _row("2026-11-06", "squat", load=140),
        _row("2026-11-07", "hinge_ballistic", load=80),
    ]

    squat = readiness_calibration._features("2026-11-10", "squat", {}, sets)
    assert squat[SETS_7D] == 2
    assert squat[SETS_28D] == 2

    # The hinge variant is a different family: it must not leak into the squat history.
    hinge = readiness_calibration._features("2026-11-10", "hinge", {}, sets)
    assert hinge[SETS_7D] == 1
    assert hinge[SETS_28D] == 1


def test_calibration_features_include_bodyweight_push_and_exclude_other_families():
    sets = [_row("2026-11-05", "horizontal_push_bw")]

    push = readiness_calibration._features("2026-11-10", "horizontal_push", {}, sets)
    assert push[SETS_7D] == 1
    assert readiness_calibration._features("2026-11-10", "squat", {}, sets)[SETS_7D] == 0

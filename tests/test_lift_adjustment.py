"""Per-lift adjustment: signed, renormalised, corroborated, one step only.

Policy numbers (weights, threshold, bands) are YAML
(`thresholds.v1.yaml` `load_adjustment`, issue #96 PR A); these tests
read them through the config object rather than restating constants.
"""

from __future__ import annotations

import pandas as pd

from strength_coach.domain.load_adjustment import LoadAdjustmentConfig
from strength_coach.features import lift_adjustment, vbt_calibration
from strength_coach.prescribe import load_guard

CONFIG = LoadAdjustmentConfig.load()


def frame(rows):
    return pd.DataFrame(rows).assign(date=lambda d: pd.to_datetime(d["date"]))


def rows(day, *, e1rm=100.0, rir=2, velocity=None, reps=5, count=3):
    out = []
    for _ in range(count):
        out.append({
            "date": day, "exercise_id": "ssb_squat", "is_working_set": True,
            "rir": rir, "e1rm_kg": e1rm, "velocity_present": velocity is not None,
            "velocity_mps": velocity, "reps": reps,
        })
    return out


def rir_only(day, *, rir=2, count=3):
    """Rows without an e1rm column, so only the RIR component can exist."""
    return [
        {"date": day, "exercise_id": "ssb_squat", "is_working_set": True,
         "rir": rir, "velocity_present": False, "velocity_mps": None, "reps": 5}
        for _ in range(count)
    ]


def test_a_performance_drop_triggers_one_downward_step():
    report = lift_adjustment.compute(
        frame(rows("2024-01-01", rir=2, e1rm=120.0)
              + rows("2024-01-08", rir=0, e1rm=80.0)),
        ["ssb_squat"],
        "2024-01-09",
    )
    entry = report["ssb_squat"]
    assert entry.triggered is True
    assert entry.adjustment <= CONFIG.lift_trigger_threshold
    assert set(entry.components) == {"e1rm", "rir"}


def test_rir_alone_never_triggers():
    report = lift_adjustment.compute(
        frame(rir_only("2024-01-08", rir=0)),
        ["ssb_squat"],
        "2024-01-09",
    )
    entry = report["ssb_squat"]
    assert "e1rm" not in entry.components
    assert entry.adjustment < 0
    assert entry.triggered is False


def test_missing_history_is_neutral():
    entry = lift_adjustment.compute(
        pd.DataFrame(), ["ssb_squat"], "2024-01-09"
    )["ssb_squat"]
    assert entry.adjustment == 0.0
    assert entry.triggered is False
    assert entry.components == {}
    assert entry.n_sets == 0


def test_adjustment_is_renormalised_by_the_weight_present():
    alone = lift_adjustment.compute(
        frame(rows("2024-01-01", e1rm=100.0, rir=None)
              + rows("2024-01-08", e1rm=40.0, rir=None)),
        ["ssb_squat"], "2024-01-09",
    )["ssb_squat"]
    with_others = lift_adjustment.compute(
        frame(rows("2024-01-01", e1rm=100.0)
              + rows("2024-01-08", e1rm=40.0, rir=2)),
        ["ssb_squat"], "2024-01-09",
    )["ssb_squat"]
    # One bad component alone carries the full weight; neutral RIR dilutes it.
    assert alone.adjustment <= -0.45
    assert alone.adjustment < with_others.adjustment


def test_a_vbt_component_can_corroborate_the_trigger():
    target = vbt_calibration.CalibrationTarget(
        exercise_id="ssb_squat", scope="lift", rep_count=5, rir_band=(1, 3),
        velocity_median=0.5, velocity_low=0.45, velocity_high=0.55,
        n_sets=12, n_sessions=3,
    )
    calibration = vbt_calibration.CalibrationResult(
        targets=[target], excluded={}, params={},
    )
    slow = [
        {**row, "velocity_present": True, "velocity_mps": 0.40}
        for row in rir_only("2024-01-08", rir=2)
    ]
    report = lift_adjustment.compute(
        frame(slow), ["ssb_squat"], "2024-01-09", calibration=calibration,
    )
    entry = report["ssb_squat"]
    assert "vbt" in entry.components
    assert entry.triggered is True


def test_one_step_down_never_stacks_or_rises():
    assert load_guard.step_down(1.0, 0, CONFIG) == (0.95, 1)
    assert load_guard.step_down(0.95, 1, CONFIG) == (0.90, 1)
    assert load_guard.step_down(0.90, 1, CONFIG) == (0.85, 2)
    assert load_guard.step_down(0.85, 2, CONFIG) == (0.85, 2)
    # Band lookup reads the same YAML ladder.
    assert load_guard.factor_for(0.60, CONFIG) == (0.95, 1)
    assert load_guard.factor_for(0.50, CONFIG) == (0.90, 1)
    assert load_guard.factor_for(None, CONFIG) == (1.0, 0)

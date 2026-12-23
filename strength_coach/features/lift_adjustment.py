"""Per-lift performance adjustment: a bounded, advisory, downward-only prior.

There is no validated per-lift readiness questionnaire. This module exists to make the
available *performance* evidence explicit, not to claim validity:

* a recent e1RM trend (performance);
* the last session's mean RIR (effort);
* the last session's velocity versus the lift's VBT calibration, when one exists.

The result is a **signed adjustment** around zero, not a 0-1 score. It is the weighted mean
of the available components' deviations from neutral, so the scale does not change with how
many components happened to be present. When it is meaningfully negative and at least one
performance component (e1RM or VBT) corroborates it, the engine may take **one** downward
step on that lift. RIR alone never triggers: it is the noisiest input. Weights and the
threshold are assumptions (ASSUMPTION-25, DEC-LIFT-READY-02).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, cast

import pandas as pd

from strength_coach.features import vbt_calibration
from strength_coach.utils import exercises

# Deliberately simple and documented rather than fitted. Neutral components (0.5) contribute
# zero; only deviations move the adjustment. The weights are relative, not absolute: the
# adjustment is renormalised by the weight actually present.
WEIGHTS = {"e1rm": 0.20, "rir": 0.15, "vbt": 0.15}
RIR_REFERENCE = 2.0          # RIR 2 is neutral (the target is 2-3); higher = easier
E1RM_TOLERANCE = 0.10        # +/-10% maps to the full 0..1 range
VELOCITY_TOLERANCE = 0.10    # +/-10% vs the calibration median
#: Signed adjustment at or below this takes one step. A design choice, not a fitted cut-point.
TRIGGER_THRESHOLD = -0.15
#: At least one of these must be present; RIR alone never triggers.
CORROBORATING = ("e1rm", "vbt")


@dataclass(frozen=True)
class LiftAdjustment:
    """One lift's signed performance adjustment, its components and the trigger state."""

    exercise_id: str
    adjustment: float          # negative = worse than expected; 0.0 is neutral
    triggered: bool
    components: Mapping[str, float]
    n_sets: int
    last_date: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "exercise_id": self.exercise_id,
            "adjustment": round(self.adjustment, 3),
            "triggered": self.triggered,
            "components": {key: round(value, 3) for key, value in self.components.items()},
            "n_sets": self.n_sets,
            "last_date": self.last_date,
        }


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, value))


def _ratio_score(ratio: float, tolerance: float) -> float:
    return _clamp(0.5 + (ratio - 1.0) / (2.0 * tolerance))


def _canonical(exercise_id: str, entities: Mapping[str, Mapping[str, Any]]) -> str:
    return str(entities.get(exercise_id, {}).get("history_equivalent_of") or exercise_id)


def _vbt_component(
    last: pd.DataFrame,
    exercise_id: str,
    calibration: vbt_calibration.CalibrationResult | vbt_calibration.RecentCalibration | None,
) -> float | None:
    if calibration is None or last.empty:
        return None
    rows = last[
        last["velocity_present"].astype(bool)
        & last["velocity_mps"].notna()
        & last["reps"].notna()
    ]
    ratios: list[float] = []
    for row in rows.itertuples():
        target = calibration.lookup(exercise_id, int(cast(Any, row.reps)))
        if target is None or not target.velocity_median:
            continue
        ratios.append(
            float(cast(Any, row.velocity_mps)) / float(target.velocity_median)
        )
    if not ratios:
        return None
    return _ratio_score(sum(ratios) / len(ratios), VELOCITY_TOLERANCE)


def _adjustment(components: Mapping[str, float]) -> tuple[float, bool]:
    """Weighted mean of the present components' deviations, and whether it triggers."""
    present = {name: value for name, value in components.items() if name in WEIGHTS}
    if not present:
        return 0.0, False
    total = sum(WEIGHTS[name] for name in present)
    adjustment = sum(
        WEIGHTS[name] * (value - 0.5) for name, value in present.items()
    ) / total
    corroborated = any(name in present for name in CORROBORATING)
    return adjustment, corroborated and adjustment <= TRIGGER_THRESHOLD


def compute(
    sets: pd.DataFrame,
    exercise_ids: Iterable[str],
    on_date: str,
    *,
    calibration: vbt_calibration.CalibrationResult | vbt_calibration.RecentCalibration | None = None,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, LiftAdjustment]:
    """One adjustment per exercise, from history up to and including the date."""
    day = pd.Timestamp(on_date)
    entities = entities if entities is not None else exercises.taxonomy().entities
    ids = list(dict.fromkeys(str(value) for value in exercise_ids))

    def neutral(exercise_id: str) -> LiftAdjustment:
        return LiftAdjustment(exercise_id, 0.0, False, {}, 0, None)

    if sets is None or sets.empty:
        return {exercise_id: neutral(exercise_id) for exercise_id in ids}

    frame = sets[sets["date"] <= day].copy()
    frame["canonical"] = [_canonical(str(value), entities) for value in frame["exercise_id"]]

    out: dict[str, LiftAdjustment] = {}
    for exercise_id in ids:
        hist = frame[frame["canonical"] == exercise_id]
        hist = hist[hist["is_working_set"].astype(bool)]
        if hist.empty:
            out[exercise_id] = neutral(exercise_id)
            continue

        last_date = hist["date"].max()
        last = hist[hist["date"] == last_date]
        components: dict[str, float] = {}

        if "e1rm_kg" in hist:
            latest = last["e1rm_kg"].max()
            prior = hist[
                (hist["date"] < last_date)
                & (hist["date"] >= last_date - pd.Timedelta(days=28))
                & hist["e1rm_kg"].notna()
            ]
            if pd.notna(latest) and not prior.empty:
                baseline = float(prior["e1rm_kg"].median())
                if baseline > 0:
                    components["e1rm"] = _ratio_score(
                        float(latest) / baseline, E1RM_TOLERANCE
                    )

        rirs = last["rir"].dropna()
        if not rirs.empty:
            components["rir"] = _clamp(0.5 + (float(rirs.mean()) - RIR_REFERENCE) / 5.0)

        vbt = _vbt_component(last, exercise_id, calibration)
        if vbt is not None:
            components["vbt"] = vbt

        adjustment, triggered = _adjustment(components)
        out[exercise_id] = LiftAdjustment(
            exercise_id=exercise_id,
            adjustment=adjustment,
            triggered=triggered,
            components=components,
            n_sets=int(len(last)),
            last_date=last_date.date().isoformat(),
        )
    return out


def as_dict(report: Mapping[str, LiftAdjustment]) -> dict[str, dict[str, Any]]:
    return {key: value.as_dict() for key, value in report.items()}

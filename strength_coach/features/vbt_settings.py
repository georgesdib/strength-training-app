"""VBT policy settings, resolved from the profile and frozen into plans (DEC-VBT-15)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from strength_coach.domain import rir as rir_mod
from strength_coach.features import vbt_analysis, vbt_calibration

_DEFAULT_CALIBRATION = vbt_calibration.CalibrationParams()


@dataclass(frozen=True)
class VbtSettings:
    """Editable VBT policy. Defaults reproduce the code constants exactly."""

    window_days: int = vbt_calibration.RECENCY_WINDOW_DAYS
    min_sets_lift: int = _DEFAULT_CALIBRATION.min_sets_lift
    min_sessions_lift: int = _DEFAULT_CALIBRATION.min_sessions_lift
    min_sets_family: int = _DEFAULT_CALIBRATION.min_sets_family
    min_distinct_loads: int = _DEFAULT_CALIBRATION.min_distinct_loads
    min_load_span: float = _DEFAULT_CALIBRATION.min_load_span
    min_load_fraction: float = _DEFAULT_CALIBRATION.min_load_fraction
    load_extrapolation_fraction: float = vbt_analysis.LOAD_EXTRAPOLATION_FRACTION
    load_median_fallback_fraction: float = vbt_analysis.LOAD_MEDIAN_FALLBACK_FRACTION
    max_extrapolated_band_mps: float = vbt_analysis.MAX_EXTRAPOLATED_BAND_MPS
    interpolated_rir_high: int = vbt_analysis.INTERPOLATED_RIR_HIGH
    # Calibration fit shape (issue #98 PR 3): profile/YAML-owned so the
    # core's per-lift VBT component and this calibration judge the same
    # band and gates. Defaults only seed direct construction in tests;
    # profile resolution requires every key (settings-defaults YAML).
    reps_min: int = _DEFAULT_CALIBRATION.reps_min
    reps_max: int = _DEFAULT_CALIBRATION.reps_max
    fit_rir_low: int = _DEFAULT_CALIBRATION.fit_rir_low
    fit_rir_high: int = _DEFAULT_CALIBRATION.fit_rir_high
    outlier_k: float = _DEFAULT_CALIBRATION.outlier_k
    outlier_min_group: int = _DEFAULT_CALIBRATION.outlier_min_group
    outlier_passes: int = _DEFAULT_CALIBRATION.outlier_passes
    pooled_min_sets_per_rep: int = _DEFAULT_CALIBRATION.pooled_min_sets_per_rep
    min_distinct_reps: int = _DEFAULT_CALIBRATION.min_distinct_reps
    target_rir_low: int = _DEFAULT_CALIBRATION.target_rir_low
    target_rir_high: int = _DEFAULT_CALIBRATION.target_rir_high
    # Lifts whose velocity signal is not trustworthy enough to prescribe from
    # (docs/technical/features/VBT-EVIDENCE.md). Empty by default: the owner rejected
    # the earlier hex-bar exclusion.
    unreliable_exercises: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not 1 <= self.window_days <= 365:
            raise ValueError("vbt.window_days must be between 1 and 365")
        if self.min_sets_lift < 1 or self.min_sessions_lift < 1 or self.min_sets_family < 1:
            raise ValueError("VBT sample gates must be positive")
        if not 0 <= self.load_extrapolation_fraction <= 0.5:
            raise ValueError("vbt.load_extrapolation_fraction must be between 0 and 0.5")
        if not 0 <= self.load_median_fallback_fraction <= 1:
            raise ValueError("vbt.load_median_fallback_fraction must be between 0 and 1")
        if self.load_median_fallback_fraction < self.load_extrapolation_fraction:
            raise ValueError(
                "vbt.load_median_fallback_fraction must be at least "
                "vbt.load_extrapolation_fraction"
            )
        if not 0 < self.max_extrapolated_band_mps <= 1:
            raise ValueError("vbt.max_extrapolated_band_mps must be between 0 and 1")
        if not 0 <= self.interpolated_rir_high <= 6:
            raise ValueError("vbt.interpolated_rir_high must be between 0 and 6")
        if not 1 <= self.reps_min <= self.reps_max:
            raise ValueError("vbt.reps_min must be positive and not exceed vbt.reps_max")
        if not 0 <= self.fit_rir_low <= self.fit_rir_high <= 5:
            raise ValueError("vbt fit RIR band must lie inside the working scale 0..5")
        rir_mod.require_target_band(self.target_rir_low, self.target_rir_high)
        if self.outlier_k <= 0 or self.outlier_min_group < 1 or self.outlier_passes < 0:
            raise ValueError("VBT outlier policy must be positive (passes may be 0)")
        if self.pooled_min_sets_per_rep < 1 or self.min_distinct_reps < 1:
            raise ValueError("VBT pooled-fit gates must be positive")

    def calibration_params(self) -> vbt_calibration.CalibrationParams:
        return vbt_calibration.CalibrationParams(
            min_sets_lift=self.min_sets_lift,
            min_sessions_lift=self.min_sessions_lift,
            min_sets_family=self.min_sets_family,
            min_distinct_loads=self.min_distinct_loads,
            min_load_span=self.min_load_span,
            min_load_fraction=self.min_load_fraction,
            reps_min=self.reps_min,
            reps_max=self.reps_max,
            fit_rir_low=self.fit_rir_low,
            fit_rir_high=self.fit_rir_high,
            outlier_k=self.outlier_k,
            outlier_min_group=self.outlier_min_group,
            outlier_passes=self.outlier_passes,
            pooled_min_sets_per_rep=self.pooled_min_sets_per_rep,
            min_distinct_reps=self.min_distinct_reps,
            target_rir_low=self.target_rir_low,
            target_rir_high=self.target_rir_high,
        )

    def policy(self) -> dict[str, Any]:
        """The analysis-only policy frozen with each plan target."""
        return {
            "load_extrapolation_fraction": self.load_extrapolation_fraction,
            "load_median_fallback_fraction": self.load_median_fallback_fraction,
            "max_extrapolated_band_mps": self.max_extrapolated_band_mps,
            "interpolated_rir_high": self.interpolated_rir_high,
        }

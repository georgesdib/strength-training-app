"""VBT policy settings, resolved from the profile and frozen into plans (DEC-VBT-15)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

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

    def calibration_params(self) -> vbt_calibration.CalibrationParams:
        return vbt_calibration.CalibrationParams(
            min_sets_lift=self.min_sets_lift,
            min_sessions_lift=self.min_sessions_lift,
            min_sets_family=self.min_sets_family,
            min_distinct_loads=self.min_distinct_loads,
            min_load_span=self.min_load_span,
            min_load_fraction=self.min_load_fraction,
        )

    def policy(self) -> dict[str, Any]:
        """The analysis-only policy frozen with each plan target."""
        return {
            "load_extrapolation_fraction": self.load_extrapolation_fraction,
            "load_median_fallback_fraction": self.load_median_fallback_fraction,
            "max_extrapolated_band_mps": self.max_extrapolated_band_mps,
            "interpolated_rir_high": self.interpolated_rir_high,
        }

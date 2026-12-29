"""Injury-ceiling + per-lift load-adjustment policy config (issue #96 PR A).

Domain-level so both the feature layer (per-lift components) and the
prescription layer (thresholds, load guard, Rust exporter) can read the
same validated object without an import cycle. YAML
(`thresholds.v1.yaml` `load_adjustment`) is authoritative and fail-fast.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from strength_coach.domain.rir import require_working_rir


@dataclass(frozen=True)
class FactorBand:
    """One injury-ceiling score band: factor + RIR bump at/above min_score."""

    min_score: float
    factor: float
    rir_bump: int


@dataclass(frozen=True)
class LoadAdjustmentConfig:
    """Injury-ceiling bands + per-lift adjustment policy (issue #96 PR A).

    YAML (`thresholds.v1.yaml` `load_adjustment`) is authoritative and
    fail-fast: the flag-off Python reducer and the flag-on Rust core
    (via the exported document) read the same numbers, so a config edit
    moves both paths and a missing key fails instead of defaulting.
    """

    factor_bands: tuple[FactorBand, ...]
    rir_cap: int
    lift_weights: Mapping[str, float]
    lift_rir_reference: float
    lift_e1rm_tolerance: float
    lift_velocity_tolerance: float
    lift_prior_window_days: int
    lift_trigger_threshold: float
    lift_corroborating: tuple[str, ...]

    @classmethod
    def from_document(cls, raw: Mapping[str, Any] | None) -> LoadAdjustmentConfig:
        """Build from the thresholds document; every key is required."""
        def req(block: Mapping[str, Any], key: str, path: str) -> Any:
            if key not in block or block[key] is None:
                raise ValueError(f"thresholds config missing required key: {path}")
            return block[key]

        def num(value: Any, path: str) -> float:
            # bool is an int subclass; a JSON true is never a policy number.
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"thresholds config {path} must be a number")
            return float(value)

        block = req(raw or {}, "load_adjustment", "load_adjustment")
        if not isinstance(block, Mapping):
            raise ValueError("thresholds config load_adjustment must be a mapping")
        bands_raw = req(block, "factor_bands", "load_adjustment.factor_bands")
        if not isinstance(bands_raw, (list, tuple)):
            raise ValueError(
                "thresholds config load_adjustment.factor_bands must be a list"
            )

        def band(row: Any) -> FactorBand:
            if not isinstance(row, Mapping):
                raise ValueError(
                    "thresholds config load_adjustment.factor_bands rows "
                    "must be mappings"
                )
            rir_bump = req(row, "rir_bump", "load_adjustment.factor_bands.rir_bump")
            if isinstance(rir_bump, bool) or not isinstance(rir_bump, int):
                raise ValueError(
                    "thresholds config load_adjustment.factor_bands.rir_bump "
                    "must be an integer"
                )
            return FactorBand(
                min_score=num(
                    req(row, "min_score", "load_adjustment.factor_bands.min_score"),
                    "load_adjustment.factor_bands.min_score",
                ),
                factor=num(
                    req(row, "factor", "load_adjustment.factor_bands.factor"),
                    "load_adjustment.factor_bands.factor",
                ),
                rir_bump=rir_bump,
            )

        bands = tuple(band(row) for row in bands_raw)
        if not bands:
            raise ValueError("thresholds config load_adjustment.factor_bands is empty")
        if any(
            bands[index].min_score <= bands[index + 1].min_score
            for index in range(len(bands) - 1)
        ):
            raise ValueError(
                "thresholds config load_adjustment.factor_bands must be "
                "strictly descending by min_score"
            )
        # The ladder is downward-only (see thresholds.v1.yaml): a lower
        # score band may never raise the factor or drop the RIR bump,
        # or the one-step-down rule could step a load back up. The
        # same ranges guard a profile override, which reaches this
        # constructor through settings_profile.
        for row in bands:
            if not 0.0 <= row.min_score <= 1.0:
                raise ValueError(
                    "thresholds config load_adjustment.factor_bands.min_score "
                    "must be between 0 and 1"
                )
            if not 0.0 < row.factor <= 1.0:
                raise ValueError(
                    "thresholds config load_adjustment.factor_bands.factor "
                    "must be in (0, 1]"
                )
            if row.rir_bump < 0:
                raise ValueError(
                    "thresholds config load_adjustment.factor_bands.rir_bump "
                    "must not be negative"
                )
        if any(
            bands[index].factor < bands[index + 1].factor
            or bands[index].rir_bump > bands[index + 1].rir_bump
            for index in range(len(bands) - 1)
        ):
            raise ValueError(
                "thresholds config load_adjustment.factor_bands must be "
                "downward-only: factor non-increasing and rir_bump "
                "non-decreasing as min_score falls"
            )
        lift = req(block, "lift", "load_adjustment.lift")
        if not isinstance(lift, Mapping):
            raise ValueError("thresholds config load_adjustment.lift must be a mapping")
        weights = req(lift, "weights", "load_adjustment.lift.weights")
        if not isinstance(weights, Mapping):
            raise ValueError("thresholds config load_adjustment.lift.weights must be a mapping")
        for key in ("e1rm", "rir", "vbt"):
            req(weights, key, f"load_adjustment.lift.weights.{key}")
        parsed_weights = {
            str(k): num(v, f"load_adjustment.lift.weights.{k}")
            for k, v in weights.items()
        }
        if any(value < 0.0 for value in parsed_weights.values()) or not (
            sum(parsed_weights.values()) > 0.0
        ):
            raise ValueError(
                "thresholds config load_adjustment.lift.weights must be "
                "non-negative with a positive total"
            )
        corroborating_raw = req(
            lift, "corroborating", "load_adjustment.lift.corroborating"
        )
        if not isinstance(corroborating_raw, (list, tuple)) or not all(
            isinstance(v, str) for v in corroborating_raw
        ):
            raise ValueError(
                "thresholds config load_adjustment.lift.corroborating must "
                "be a list of component names"
            )
        corroborating = tuple(corroborating_raw)
        if (
            not corroborating
            or len(set(corroborating)) != len(corroborating)
            or not set(corroborating) <= set(weights)
        ):
            raise ValueError(
                "thresholds config load_adjustment.lift.corroborating must be "
                "a non-empty subset of the weight keys"
            )
        rir_reference = num(
            req(lift, "rir_reference", "load_adjustment.lift.rir_reference"),
            "load_adjustment.lift.rir_reference",
        )
        if not 0.0 <= rir_reference <= 5.0:
            raise ValueError(
                "thresholds config load_adjustment.lift.rir_reference must "
                "be on the working RIR scale (0 to 5)"
            )
        tolerances: dict[str, float] = {}
        for key in ("e1rm_tolerance", "velocity_tolerance"):
            tolerances[key] = num(
                req(lift, key, f"load_adjustment.lift.{key}"),
                f"load_adjustment.lift.{key}",
            )
            # Both divide a ratio deviation; zero or negative would
            # invert or blow up the component score.
            if tolerances[key] <= 0.0:
                raise ValueError(
                    f"thresholds config load_adjustment.lift.{key} must "
                    "be positive"
                )
        prior_window_days = req(
            lift, "prior_window_days", "load_adjustment.lift.prior_window_days"
        )
        if (
            isinstance(prior_window_days, bool)
            or not isinstance(prior_window_days, int)
            or prior_window_days < 1
        ):
            raise ValueError(
                "thresholds config load_adjustment.lift.prior_window_days "
                "must be a positive integer"
            )
        trigger_threshold = num(
            req(lift, "trigger_threshold", "load_adjustment.lift.trigger_threshold"),
            "load_adjustment.lift.trigger_threshold",
        )
        # The signed adjustment lives in [-0.5, 0.5] and only a
        # negative reading may step a load down; a positive trigger
        # would fire on neutral evidence.
        if not -0.5 <= trigger_threshold <= 0.0:
            raise ValueError(
                "thresholds config load_adjustment.lift.trigger_threshold "
                "must be between -0.5 and 0"
            )
        return cls(
            factor_bands=bands,
            # Absolute cap, so the working-RIR invariant bounds
            # it fail-fast (DEC-RIR-01): YAML cannot widen the
            # effort scale the core types as WorkingRir.
            rir_cap=require_working_rir(
                req(block, "rir_cap", "load_adjustment.rir_cap"),
                "load_adjustment.rir_cap",
            ),
            lift_weights=MappingProxyType(parsed_weights),
            lift_rir_reference=rir_reference,
            lift_e1rm_tolerance=tolerances["e1rm_tolerance"],
            lift_velocity_tolerance=tolerances["velocity_tolerance"],
            lift_prior_window_days=prior_window_days,
            lift_trigger_threshold=trigger_threshold,
            lift_corroborating=corroborating,
        )

    @classmethod
    def load(cls) -> LoadAdjustmentConfig:
        from strength_coach.utils import config_io

        raw, _source = config_io.load_yaml("thresholds")
        return cls.from_document(raw)

    def as_document(self) -> dict[str, Any]:
        """The exported-document shape the Rust core consumes."""
        return {
            "factor_bands": [
                {
                    "min_score": band.min_score,
                    "factor": band.factor,
                    "rir_bump": band.rir_bump,
                }
                for band in self.factor_bands
            ],
            "rir_cap": self.rir_cap,
            "lift_weights": dict(self.lift_weights),
            "lift_trigger_threshold": self.lift_trigger_threshold,
            "lift_corroborating": list(self.lift_corroborating),
            # Component-derivation policy (issue #98 PR 3): the core
            # derives e1RM/RIR/VBT components from raw history rows
            # with the same YAML values the flag-off compute reads.
            "lift_rir_reference": self.lift_rir_reference,
            "lift_e1rm_tolerance": self.lift_e1rm_tolerance,
            "lift_velocity_tolerance": self.lift_velocity_tolerance,
            "lift_prior_window_days": self.lift_prior_window_days,
        }



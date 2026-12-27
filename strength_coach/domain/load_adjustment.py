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

        block = req(raw or {}, "load_adjustment", "load_adjustment")
        bands_raw = req(block, "factor_bands", "load_adjustment.factor_bands")
        bands = tuple(
            FactorBand(
                min_score=float(req(row, "min_score", "load_adjustment.factor_bands.min_score")),
                factor=float(req(row, "factor", "load_adjustment.factor_bands.factor")),
                rir_bump=int(req(row, "rir_bump", "load_adjustment.factor_bands.rir_bump")),
            )
            for row in bands_raw
        )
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
        lift = req(block, "lift", "load_adjustment.lift")
        weights = req(lift, "weights", "load_adjustment.lift.weights")
        if not isinstance(weights, Mapping):
            raise ValueError("thresholds config load_adjustment.lift.weights must be a mapping")
        for key in ("e1rm", "rir", "vbt"):
            req(weights, key, f"load_adjustment.lift.weights.{key}")
        corroborating = tuple(
            str(v)
            for v in req(lift, "corroborating", "load_adjustment.lift.corroborating")
        )
        if not corroborating or not set(corroborating) <= set(weights):
            raise ValueError(
                "thresholds config load_adjustment.lift.corroborating must be "
                "a non-empty subset of the weight keys"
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
            lift_weights=MappingProxyType(
                {str(k): float(v) for k, v in weights.items()}
            ),
            lift_rir_reference=float(
                req(lift, "rir_reference", "load_adjustment.lift.rir_reference")
            ),
            lift_e1rm_tolerance=float(
                req(lift, "e1rm_tolerance", "load_adjustment.lift.e1rm_tolerance")
            ),
            lift_velocity_tolerance=float(
                req(lift, "velocity_tolerance", "load_adjustment.lift.velocity_tolerance")
            ),
            lift_prior_window_days=int(
                req(lift, "prior_window_days", "load_adjustment.lift.prior_window_days")
            ),
            lift_trigger_threshold=float(
                req(lift, "trigger_threshold", "load_adjustment.lift.trigger_threshold")
            ),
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
        }



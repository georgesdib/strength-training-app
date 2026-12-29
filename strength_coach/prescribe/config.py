"""Thresholds that change a prescribed load.

Kept separate from the rule document on purpose: the constitution says *what* is acceptable
(RIR 2-3), this file says *how* to turn an e1RM into a number on the bar (increment,
rounding, e1RM window). Both are config; neither belongs in code.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from strength_coach.domain.load_adjustment import FactorBand, LoadAdjustmentConfig
from strength_coach.utils import config_io

__all__ = ["FactorBand", "LoadAdjustmentConfig", "Thresholds", "as_dict"]

# The three ways an e1RM can be selected from a window of set-level estimates. The names are
# config values, so they are defined once here and compared by identity in the engine rather
# than spelled out as string literals in two places (DEC-E1RM-SOURCE-01).
E1RM_BEST_USABLE = "best_usable"
E1RM_MEDIAN = "median"
E1RM_MOST_RECENT = "most_recent"
E1RM_SOURCES = (E1RM_BEST_USABLE, E1RM_MEDIAN, E1RM_MOST_RECENT)


@dataclass(frozen=True)
class Thresholds:
    """Validated prescription thresholds loaded from the versioned configuration."""

    increment_kg: float
    per_exercise_increment_kg: Mapping[str, float]
    rounding: str
    e1rm_window_days: int
    e1rm_source: str
    fatigue_load_multiplier: float
    back_flare_erector_sets: int
    back_flare_erector_added_kg: float
    back_flare_main_rir: int
    back_flare_mild_main_rir: int
    continuity_short_days: int
    continuity_medium_days: int
    continuity_long_days: int
    continuity_medium_multiplier: float
    continuity_long_multiplier: float
    continuity_rir_bump: int
    continuity_anchor_max_excess: float
    core_min_factor: float
    core_max_factor: float
    automatic_load_stack_floor: float
    e1rm_robust_window_days: int
    # Set-level e1RM rep caps (thresholds YAML load block, profile-
    # overridable): reliable = full quality, usable = accepted at all.
    e1rm_max_reliable_reps: int
    e1rm_max_usable_reps: int
    # Advisory only: these never alter a load, so they are grouped and named explicitly rather
    # than sitting among the load arithmetic (DEC-E1RM-PLAUS-01).
    plausibility_enabled: bool
    plausibility_reference_days: int
    plausibility_min_sets: int
    plausibility_max_above_reference: float
    load_adjustment: LoadAdjustmentConfig
    source_path: Path = Path()

    def increment_for(self, exercise_id: str) -> float:
        """Return an exercise-specific load increment or the configured default."""
        return float(self.per_exercise_increment_kg.get(str(exercise_id), self.increment_kg))

    @classmethod
    def from_document(
        cls, raw: Mapping[str, Any] | None, *, source: Path | None = None,
    ) -> Thresholds:
        """Build from an already-parsed document.

        The core-boundary path uses this: the document is part of the input, so the engine never
        reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        if not raw:
            raise ValueError("thresholds config missing required key: load")
        def req(block: Mapping[str, Any], key: str, path: str) -> Any:
            if key not in block or block[key] is None:
                raise ValueError(f"thresholds config missing required key: {path}")
            return block[key]
        load = req(raw, "load", "load")
        # Validate present values first so specific errors win over missing-key errors.
        if "rounding" in load and str(load["rounding"]) != "down":
            # Rounding up would prescribe a load above the target RIR, so only "down" is
            # implemented; the config value exists to make that a deliberate choice.
            raise ValueError(f"unsupported rounding mode: {load.get('rounding')!r}")
        # A selector name that silently fell back to the default would be worse than an
        # error: the athlete would believe they had changed the load basis and they would
        # not have (the lesson of the readiness merge-strategy guard).
        e1rm_source = str(load.get("e1rm_source", ""))
        if e1rm_source and e1rm_source not in E1RM_SOURCES:
            raise ValueError(
                f"unsupported e1rm_source: {e1rm_source!r}; "
                f"expected one of {', '.join(E1RM_SOURCES)}"
            )
        e1rm_window_days = int(req(load, "e1rm_window_days", "load.e1rm_window_days")) \
            if "e1rm_window_days" in load else 0
        robust_window_days = int(req(load, "e1rm_robust_window_days", "load.e1rm_robust_window_days")) \
            if "e1rm_robust_window_days" in load else 0
        if e1rm_window_days and robust_window_days > e1rm_window_days:
            # The median must not average over sets the outer window excluded, or the
            # recorded window and the estimator would disagree about their own inputs.
            raise ValueError(
                f"e1rm_robust_window_days ({robust_window_days}) must not exceed "
                f"e1rm_window_days ({e1rm_window_days})"
            )
        max_reliable_reps = int(req(load, "e1rm_max_reliable_reps", "load.e1rm_max_reliable_reps"))
        max_usable_reps = int(req(load, "e1rm_max_usable_reps", "load.e1rm_max_usable_reps"))
        if max_reliable_reps <= 0 or max_reliable_reps > max_usable_reps:
            raise ValueError(
                "load.e1rm_max_reliable_reps must be positive and not exceed "
                "load.e1rm_max_usable_reps"
            )
        req(load, "rounding", "load.rounding")
        if not e1rm_source:
            req(load, "e1rm_source", "load.e1rm_source")
        if not e1rm_window_days:
            req(load, "e1rm_window_days", "load.e1rm_window_days")
        if not robust_window_days:
            req(load, "e1rm_robust_window_days", "load.e1rm_robust_window_days")
        modifiers = req(raw, "modifiers", "modifiers")
        continuity = req(raw, "continuity", "continuity")
        plausibility = req(raw, "plausibility", "plausibility")
        return cls(
            increment_kg=float(req(load, "increment_kg", "load.increment_kg")),
            per_exercise_increment_kg=MappingProxyType(
                {str(k): float(v) for k, v in req(load, "per_exercise_increment_kg", "load.per_exercise_increment_kg").items()}
            ),
            rounding="down",
            e1rm_window_days=e1rm_window_days,
            e1rm_source=e1rm_source,
            e1rm_robust_window_days=robust_window_days,
            e1rm_max_reliable_reps=max_reliable_reps,
            e1rm_max_usable_reps=max_usable_reps,
            plausibility_enabled=bool(req(plausibility, "enabled", "plausibility.enabled")),
            plausibility_reference_days=int(req(plausibility, "reference_days", "plausibility.reference_days")),
            plausibility_min_sets=max(1, int(req(plausibility, "min_sets", "plausibility.min_sets"))),
            plausibility_max_above_reference=float(
                req(plausibility, "max_above_reference", "plausibility.max_above_reference")
            ),
            fatigue_load_multiplier=float(req(modifiers, "fatigue_load_multiplier", "modifiers.fatigue_load_multiplier")),
            back_flare_erector_sets=int(req(modifiers, "back_flare_erector_sets", "modifiers.back_flare_erector_sets")),
            back_flare_erector_added_kg=float(req(modifiers, "back_flare_erector_added_kg", "modifiers.back_flare_erector_added_kg")),
            back_flare_main_rir=int(req(modifiers, "back_flare_main_rir", "modifiers.back_flare_main_rir")),
            back_flare_mild_main_rir=int(
                req(modifiers, "back_flare_mild_main_rir", "modifiers.back_flare_mild_main_rir")
            ),
            continuity_short_days=int(req(continuity, "short_gap_days", "continuity.short_gap_days")),
            continuity_medium_days=int(req(continuity, "medium_gap_days", "continuity.medium_gap_days")),
            continuity_long_days=int(req(continuity, "long_gap_days", "continuity.long_gap_days")),
            continuity_medium_multiplier=float(
                req(continuity, "medium_load_multiplier", "continuity.medium_load_multiplier")
            ),
            continuity_long_multiplier=float(
                req(continuity, "long_load_multiplier", "continuity.long_load_multiplier")
            ),
            continuity_rir_bump=int(req(continuity, "rir_bump", "continuity.rir_bump")),
            continuity_anchor_max_excess=float(
                req(continuity, "anchor_max_excess", "continuity.anchor_max_excess")
            ),
            core_min_factor=float(req(modifiers, "core_min_factor", "modifiers.core_min_factor")),
            core_max_factor=float(req(modifiers, "core_max_factor", "modifiers.core_max_factor")),
            automatic_load_stack_floor=float(
                req(modifiers, "automatic_load_stack_floor", "modifiers.automatic_load_stack_floor")
            ),
            load_adjustment=LoadAdjustmentConfig.from_document(raw),
            source_path=source or Path(),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> Thresholds:
        """Load and validate prescription thresholds from YAML."""
        raw, source = config_io.load_yaml("thresholds", path)
        return cls.from_document(raw, source=source)


def as_dict(thresholds: Thresholds) -> dict[str, Any]:
    return {
        "increment_kg": thresholds.increment_kg,
        "per_exercise_increment_kg": dict(thresholds.per_exercise_increment_kg),
        "rounding": thresholds.rounding,
        "e1rm_window_days": thresholds.e1rm_window_days,
        "e1rm_source": thresholds.e1rm_source,
        "e1rm_robust_window_days": thresholds.e1rm_robust_window_days,
        "e1rm_max_reliable_reps": thresholds.e1rm_max_reliable_reps,
        "e1rm_max_usable_reps": thresholds.e1rm_max_usable_reps,
        "plausibility_enabled": thresholds.plausibility_enabled,
        "plausibility_reference_days": thresholds.plausibility_reference_days,
        "plausibility_min_sets": thresholds.plausibility_min_sets,
        "plausibility_max_above_reference": thresholds.plausibility_max_above_reference,
        "fatigue_load_multiplier": thresholds.fatigue_load_multiplier,
        "back_flare_erector_sets": thresholds.back_flare_erector_sets,
        "back_flare_erector_added_kg": thresholds.back_flare_erector_added_kg,
        "back_flare_main_rir": thresholds.back_flare_main_rir,
        "back_flare_mild_main_rir": thresholds.back_flare_mild_main_rir,
        "continuity_short_days": thresholds.continuity_short_days,
        "continuity_medium_days": thresholds.continuity_medium_days,
        "continuity_long_days": thresholds.continuity_long_days,
        "continuity_medium_multiplier": thresholds.continuity_medium_multiplier,
        "continuity_long_multiplier": thresholds.continuity_long_multiplier,
        "continuity_rir_bump": thresholds.continuity_rir_bump,
        "continuity_anchor_max_excess": thresholds.continuity_anchor_max_excess,
        "core_min_factor": thresholds.core_min_factor,
        "core_max_factor": thresholds.core_max_factor,
        "automatic_load_stack_floor": thresholds.automatic_load_stack_floor,
        "load_adjustment": thresholds.load_adjustment.as_document(),
    }

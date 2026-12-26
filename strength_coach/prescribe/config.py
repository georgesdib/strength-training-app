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

from strength_coach.utils import config_io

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
    continuity_short_days: int = 14
    continuity_medium_days: int = 28
    continuity_long_days: int = 56
    continuity_medium_multiplier: float = 0.95
    continuity_long_multiplier: float = 0.90
    continuity_rir_bump: int = 1
    continuity_anchor_max_excess: float = 0.0
    core_min_factor: float = 0.75
    core_max_factor: float = 1.0
    automatic_load_stack_floor: float = 0.80
    e1rm_robust_window_days: int = 28
    # Advisory only: these never alter a load, so they are grouped and named explicitly rather
    # than sitting among the load arithmetic (DEC-E1RM-PLAUS-01).
    plausibility_enabled: bool = True
    plausibility_reference_days: int = 28
    plausibility_min_sets: int = 3
    plausibility_max_above_reference: float = 0.05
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
        raw = raw or {}
        load = raw.get("load") or {}
        modifiers = raw.get("modifiers") or {}
        continuity = raw.get("continuity") or {}
        plausibility = raw.get("plausibility") or {}
        if str(load.get("rounding", "down")) != "down":
            # Rounding up would prescribe a load above the target RIR, so only "down" is
            # implemented; the config value exists to make that a deliberate choice.
            raise ValueError(f"unsupported rounding mode: {load.get('rounding')!r}")
        # A selector name that silently fell back to the default would be worse than an
        # error: the athlete would believe they had changed the load basis and they would
        # not have (the lesson of the readiness merge-strategy guard).
        e1rm_source = str(load.get("e1rm_source", E1RM_BEST_USABLE))
        if e1rm_source not in E1RM_SOURCES:
            raise ValueError(
                f"unsupported e1rm_source: {e1rm_source!r}; "
                f"expected one of {', '.join(E1RM_SOURCES)}"
            )
        e1rm_window_days = int(load.get("e1rm_window_days", 84))
        robust_window_days = int(load.get("e1rm_robust_window_days", 28))
        if robust_window_days > e1rm_window_days:
            # The median must not average over sets the outer window excluded, or the
            # recorded window and the estimator would disagree about their own inputs.
            raise ValueError(
                f"e1rm_robust_window_days ({robust_window_days}) must not exceed "
                f"e1rm_window_days ({e1rm_window_days})"
            )
        return cls(
            increment_kg=float(load.get("increment_kg", 2.5)),
            per_exercise_increment_kg=MappingProxyType(
                {str(k): float(v) for k, v in (load.get("per_exercise_increment_kg") or {}).items()}
            ),
            rounding="down",
            e1rm_window_days=e1rm_window_days,
            e1rm_source=e1rm_source,
            e1rm_robust_window_days=robust_window_days,
            plausibility_enabled=bool(plausibility.get("enabled", True)),
            plausibility_reference_days=int(plausibility.get("reference_days", 28)),
            plausibility_min_sets=max(1, int(plausibility.get("min_sets", 3))),
            plausibility_max_above_reference=float(
                plausibility.get("max_above_reference", 0.05)
            ),
            fatigue_load_multiplier=float(modifiers.get("fatigue_load_multiplier", 0.95)),
            back_flare_erector_sets=int(modifiers.get("back_flare_erector_sets", 3)),
            back_flare_erector_added_kg=float(modifiers.get("back_flare_erector_added_kg", 0)),
            back_flare_main_rir=int(modifiers.get("back_flare_main_rir", 3)),
            back_flare_mild_main_rir=int(
                modifiers.get("back_flare_mild_main_rir", 2)
            ),
            continuity_short_days=int(continuity.get("short_gap_days", 14)),
            continuity_medium_days=int(continuity.get("medium_gap_days", 28)),
            continuity_long_days=int(continuity.get("long_gap_days", 56)),
            continuity_medium_multiplier=float(
                continuity.get("medium_load_multiplier", 0.95)
            ),
            continuity_long_multiplier=float(
                continuity.get("long_load_multiplier", 0.90)
            ),
            continuity_rir_bump=int(continuity.get("rir_bump", 1)),
            continuity_anchor_max_excess=float(
                continuity.get("anchor_max_excess", 0.0)
            ),
            core_min_factor=float(modifiers.get("core_min_factor", 0.75)),
            core_max_factor=float(modifiers.get("core_max_factor", 1.0)),
            automatic_load_stack_floor=float(
                modifiers.get("automatic_load_stack_floor", 0.80)
            ),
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
    }

"""Standardised main-lift ramp sets.

Warm-ups are separate from working sets: they are not counted as volume, not persisted as
clean sets, and not used for e1RM. Their loads are derived from the final working load and
rounded down to the item's increment, so a deload or readiness reduction also updates them.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from strength_coach.prescribe import loads
from strength_coach.prescribe.models import PrescriptionItem, WarmupSet
from strength_coach.utils import config_io


@dataclass(frozen=True)
class WarmupConfig:
    """Settings for generating warm-up ramps for prescribed working loads."""

    enabled: bool = True
    percents: tuple[float, ...] = (0.50, 0.70, 0.85)
    reps: tuple[int, ...] = (5, 3, 2)
    apply_to_essential: bool = True
    # A first set on the empty bar, capped at the first percentage rung so a light working
    # load never prescribes a bar set heavier than the ramp. Zero disables the extra set.
    bar_kg: float = 20.0
    bar_reps: int = 10
    source_path: Path = Path()

    @classmethod
    def from_document(cls, raw: Mapping[str, Any] | None, *, source: Path | None = None) -> WarmupConfig:
        """Build from an already-parsed document.

        The core-boundary path uses this: the document is part of the input, so the engine never
        reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        raw = raw or {}
        percents = tuple(float(x) for x in raw.get("percents", [0.50, 0.70, 0.85]))
        reps = tuple(int(x) for x in raw.get("reps", [5, 3, 2]))
        if len(percents) != len(reps):
            raise ValueError("warmup percents and reps must have the same length")
        if any(not 0 < p < 1 for p in percents) or any(r <= 0 for r in reps):
            raise ValueError("warmup percents must be in (0, 1) and reps positive")
        bar_kg = float(raw.get("bar_kg", 20.0))
        bar_reps = int(raw.get("bar_reps", 10))
        if bar_kg < 0 or bar_reps <= 0:
            raise ValueError("warmup bar weight must be non-negative and bar reps positive")
        return cls(
            enabled=bool(raw.get("enabled", True)),
            percents=percents,
            reps=reps,
            apply_to_essential=bool(raw.get("apply_to_essential", True)),
            bar_kg=bar_kg,
            bar_reps=bar_reps,
            source_path=source or Path(),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> WarmupConfig:
        """Read the shipped document through the config adapter and build from it."""
        raw, source = config_io.load_yaml("warmup", path)
        return cls.from_document(raw, source=source)


def for_item(
    item: PrescriptionItem, config: WarmupConfig | None = None,
) -> tuple[WarmupSet, ...]:
    """Build ramp sets from the heaviest planned set.

    A structured item's summary load is its back-off load, so the ramp cannot follow it, and
    the heaviest group is not necessarily the first one. Order and roles are not read here:
    the ramp is the same whichever way a future structure is ordered (DEC-RESOLVER-18).
    """
    cfg = config if config is not None else WarmupConfig.load()
    reference_load = item.load_kg
    if item.set_groups:
        group_loads = [
            float(group.load_kg) for group in item.set_groups
            if group.load_kg is not None
        ]
        if group_loads:
            reference_load = max(group_loads)
    if not cfg.enabled or reference_load is None or reference_load <= 0:
        return ()
    if cfg.apply_to_essential and not item.essential:
        return ()
    out = []
    for percent, reps in zip(cfg.percents, cfg.reps, strict=False):
        out.append(WarmupSet(
            percent=percent,
            reps=reps,
            load_kg=loads.round_down(
                reference_load * percent, item.rounding_increment_kg
            ),
        ))
    if cfg.bar_kg > 0 and out:
        bar_load = loads.round_down(
            min(cfg.bar_kg, out[0].load_kg), item.rounding_increment_kg
        )
        # A bar set at the same load as the first rung adds nothing, and a bar at or above
        # the working load is not a warm-up.
        if 0 < bar_load < reference_load and bar_load < out[0].load_kg:
            out.insert(0, WarmupSet(
                percent=round(bar_load / reference_load, 3),
                reps=cfg.bar_reps,
                load_kg=bar_load,
            ))
    return tuple(out)


def attach(
    items: tuple[PrescriptionItem, ...], config: WarmupConfig | None = None,
) -> tuple[PrescriptionItem, ...]:
    cfg = config if config is not None else WarmupConfig.load()
    return tuple(replace(item, warmup=for_item(item, cfg)) for item in items)


def refresh(
    items: tuple[PrescriptionItem, ...], config: WarmupConfig | None = None,
) -> tuple[PrescriptionItem, ...]:
    """Rebuild ramps after a load-changing modifier such as a deload."""
    return attach(items, config)

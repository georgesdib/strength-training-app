"""Soft, regional injury preference for resolver assignment scoring.

The hard safety boundary is the injury signal's exclusion set; this module only scores how
much a built prescription loads each *active* region, so the beam can prefer a lift that spares
the sore region when everything else is equal. It never filters a candidate, never vetoes, and
never boosts a lift; a penalty of zero means "no preference", not "safe".

The model is a reviewed policy assumption, not a measurement: region -> demand dimension
weights live in config/injury-preference.v1.yaml, demand levels come from the evidence-graded
catalogue, and an unknown demand is neutral.
"""

from __future__ import annotations

import datetime as dt
import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from strength_coach.features import demands, injury_signal
from strength_coach.prescribe.models import Prescription
from strength_coach.utils import config_io, yaml_files

SCHEMA_VERSION = "1.0.0"


class InjuryPreferenceError(ValueError):
    """The injury-preference configuration is invalid."""

    code = "config.injury_preference"


@dataclass(frozen=True)
class InjuryLoad:
    """The highest active-region load for one prescription, plus the per-region detail."""

    load: float
    region: str | None
    by_region: Mapping[str, float] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "load": round(self.load, 6),
            "region": self.region,
            "by_region": {key: round(value, 6) for key, value in self.by_region.items()},
        }

    @property
    def active(self) -> bool:
        return self.load > 0.0 and self.region is not None


@dataclass(frozen=True)
class InjuryPreferenceConfig:
    """Validated region -> demand weights and level values."""

    levels: Mapping[str, float]
    regions: Mapping[str, Mapping[str, float]]
    reviewed_on: str
    digest: str
    source_path: Path

    @classmethod
    def load(cls, path: str | Path | None = None) -> InjuryPreferenceConfig:
        source = (
            config_io.document_path("injury_preference") if path is None else Path(path)
        )
        if not source.exists():
            # A missing file is "no preference configured", not an error: the resolver stays
            # exactly as it was before the feature existed.
            return cls(
                levels=_default_levels(),
                regions={},
                reviewed_on="",
                digest="",
                source_path=source,
            )
        body, _loaded = config_io.read_text("injury_preference", source)
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        return _parse(str(source), digest, body)

    @classmethod
    def from_document(
        cls,
        raw: Mapping[str, Any],
        *,
        injuries: injury_signal.InjuryConfig | None = None,
    ) -> InjuryPreferenceConfig:
        """Build from an already-parsed document and its injury-region document."""
        return _from_raw("<document>", raw, "", injuries)


def _default_levels() -> dict[str, float]:
    return {"high": 1.0, "moderate": 0.5, "low": 0.0, "unknown": 0.5}


@lru_cache(maxsize=8)
def _parse(source_name: str, digest: str, body: str) -> InjuryPreferenceConfig:
    return _from_raw(source_name, yaml_files.load_yaml_text(body) or {}, digest, None)


def _from_raw(
    source_name: str,
    raw: Mapping[str, Any],
    digest: str,
    injuries: injury_signal.InjuryConfig | None,
) -> InjuryPreferenceConfig:
    if not isinstance(raw, Mapping):
        raise InjuryPreferenceError(f"{source_name}: the file must be an object")
    schema = str(raw.get("schema_version") or "")
    if schema != SCHEMA_VERSION:
        raise InjuryPreferenceError(
            f"{source_name}: schema_version must be {SCHEMA_VERSION!r}, got {schema!r}"
        )
    reviewed = str(raw.get("reviewed_on") or "")
    try:
        dt.date.fromisoformat(reviewed)
    except ValueError as exc:
        raise InjuryPreferenceError(
            f"{source_name}: reviewed_on must be an ISO date, got {reviewed!r}"
        ) from exc

    levels_raw = raw.get("levels") or {}
    unknown_levels = sorted(set(map(str, levels_raw)) - set(demands.LEVELS))
    if unknown_levels:
        raise InjuryPreferenceError(
            f"{source_name}: unknown demand levels {unknown_levels}"
        )
    levels = _default_levels()
    for name, value in levels_raw.items():
        levels[str(name)] = _bounded_float(value, f"levels.{name}", source_name)

    injuries = injuries if injuries is not None else injury_signal.InjuryConfig.load()
    expected = set(injuries.regions)
    regions_raw = raw.get("regions") or {}
    if not isinstance(regions_raw, Mapping):
        raise InjuryPreferenceError(f"{source_name}: regions must be an object")
    mapped = {str(key) for key in regions_raw}
    missing = sorted(expected - mapped)
    extra = sorted(mapped - expected)
    if missing:
        raise InjuryPreferenceError(
            f"{source_name}: no preference mapping for region(s) {missing}"
        )
    if extra:
        raise InjuryPreferenceError(
            f"{source_name}: unknown region(s) {extra}"
        )

    regions: dict[str, Mapping[str, float]] = {}
    for region, weights_raw in regions_raw.items():
        if not isinstance(weights_raw, Mapping) or not weights_raw:
            raise InjuryPreferenceError(
                f"{source_name}: region {region!r} needs at least one dimension"
            )
        weights: dict[str, float] = {}
        for dimension, value in weights_raw.items():
            dimension = str(dimension)
            if dimension not in demands.DIMENSIONS:
                raise InjuryPreferenceError(
                    f"{source_name}: region {region!r} has unknown dimension "
                    f"{dimension!r}"
                )
            weights[dimension] = _bounded_float(
                value, f"regions.{region}.{dimension}", source_name
            )
        if not any(weight > 0 for weight in weights.values()):
            raise InjuryPreferenceError(
                f"{source_name}: region {region!r} has no positive weight"
            )
        regions[str(region)] = weights
    return InjuryPreferenceConfig(
        levels=levels,
        regions=regions,
        reviewed_on=reviewed,
        digest=digest,
        source_path=Path(source_name),
    )


def _bounded_float(value: Any, where: str, source: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise InjuryPreferenceError(
            f"{source}: {where} must be a number, got {value!r}"
        ) from exc
    if not 0.0 <= number <= 1.0:
        raise InjuryPreferenceError(
            f"{source}: {where} must be between 0 and 1, got {number}"
        )
    return number


def _active_rules(
    signal: Mapping[str, Any], cfg: InjuryPreferenceConfig
) -> list[tuple[str, Mapping[str, float], set[str]]]:
    """Active regions that have both a positive weight row and linked exercises."""
    states = signal.get("regions") or {}
    active: list[tuple[str, Mapping[str, float], set[str]]] = []
    for region, weights in cfg.regions.items():
        state = states.get(region)
        if not isinstance(state, Mapping) or state.get("status") != injury_signal.STATUS_ACTIVE:
            continue
        linked = set(map(str, state.get("linked_exercises") or ()))
        if not linked or sum(weights.values()) <= 0:
            continue
        active.append((region, weights, linked))
    return active


def _risk_for(
    exercise_id: str,
    active: list[tuple[str, Mapping[str, float], set[str]]],
    cfg: InjuryPreferenceConfig,
    catalogue: demands.DemandCatalogue,
) -> tuple[float, str | None]:
    best_load = 0.0
    best_region: str | None = None
    for region, weights, linked in active:
        if exercise_id not in linked:
            continue
        score = 0.0
        for dimension, weight in weights.items():
            score += weight * cfg.levels.get(
                catalogue.level(exercise_id, dimension), 0.0
            )
        load = score / sum(weights.values())
        if load > best_load:
            best_load = load
            best_region = region
    return best_load, best_region


def exercise_risk(
    exercise_ids: Sequence[str],
    *,
    signal: Mapping[str, Any],
    config: InjuryPreferenceConfig | None = None,
    catalogue: demands.DemandCatalogue | None = None,
) -> dict[str, tuple[float, str | None]]:
    """Risk of one exercise per active region, for candidate pre-ordering.

    The same weighted demand as `regional_load`, but for a single working set. Candidates with
    no link to an active region score zero; unrelated exercises keep their relative order.
    """
    cfg = config if config is not None else InjuryPreferenceConfig.load()
    active = _active_rules(signal, cfg) if cfg.regions else []
    if not active:
        return {}
    catalogue = catalogue if catalogue is not None else demands.load()
    return {
        exercise_id: _risk_for(exercise_id, active, cfg, catalogue)
        for exercise_id in exercise_ids
    }


def regional_load(
    prescription: Prescription,
    *,
    config: InjuryPreferenceConfig | None = None,
    catalogue: demands.DemandCatalogue | None = None,
) -> InjuryLoad:
    """Score the prescription's load on every active, mapped region.

    The returned load is the maximum over active regions, normalised by the session's total
    working sets. It is a soft ordinal score, not a physiological quantity.
    """
    cfg = config if config is not None else InjuryPreferenceConfig.load()
    if not cfg.regions:
        return InjuryLoad(0.0, None, {})
    signal = prescription.notes.get("injury_signal") or {}
    states = signal.get("regions") or {}
    if not states:
        return InjuryLoad(0.0, None, {})
    total_sets = sum(max(0, int(item.sets or 0)) for item in prescription.items)
    if total_sets <= 0:
        return InjuryLoad(0.0, None, {})
    active = _active_rules(signal, cfg)
    if not active:
        # No active region: do not parse the demand catalogue, which every plan would pay for.
        return InjuryLoad(0.0, None, {})
    catalogue = catalogue if catalogue is not None else demands.load()

    by_region: dict[str, float] = {}
    for region, weights, linked in active:
        weight_total = sum(weights.values())
        weighted = 0.0
        for item in prescription.items:
            sets = max(0, int(item.sets or 0))
            if sets == 0 or item.exercise_id not in linked:
                continue
            score = 0.0
            for dimension, weight in weights.items():
                score += weight * cfg.levels.get(catalogue.level(item.exercise_id, dimension), 0.0)
            weighted += sets * (score / weight_total)
        load = weighted / total_sets
        if load > 0:
            by_region[region] = round(min(1.0, load), 6)

    if not by_region:
        return InjuryLoad(0.0, None, {})
    region = max(sorted(by_region), key=lambda name: by_region[name])
    return InjuryLoad(load=by_region[region], region=region, by_region=by_region)

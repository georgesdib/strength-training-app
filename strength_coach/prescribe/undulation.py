"""Weekly undulation: a cycle of rep-scheme layers keyed to the declared week.

Deliberately small. The evidence says undulating and linear periodization are comparable, so
this exists to vary the stimulus and manage fatigue, not to promise extra gains. When no block
anchor is declared there is no week index, and the day templates apply unchanged.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from strength_coach.utils import config_io


class UndulationError(ValueError):
    """The undulation schedule is invalid."""

    code = "config.undulation"


@dataclass(frozen=True)
class Undulation:
    """Rep-scheme undulation settings and the selected scheme for a session."""

    enabled: bool
    cycle_weeks: int
    weeks: Mapping[int, Mapping[str, str]]
    #: YAML fallback scheme names per layer (issue #98 PR 1).
    fallback_main: str = "strength"
    fallback_accessory: str = "accessory"

    def fallback_for(self, essential: bool) -> str:
        """The configured fallback scheme for the slot's DUP layer."""
        return self.fallback_main if essential else self.fallback_accessory

    def for_week(self, week_index: int) -> Mapping[str, str] | None:
        if not self.enabled or self.cycle_weeks <= 0 or week_index < 1:
            return None
        position = ((week_index - 1) % self.cycle_weeks) + 1
        return self.weeks.get(position)

    @classmethod
    def from_document(cls, raw: Mapping[str, Any] | None) -> Undulation:
        """Build from an already-parsed document.

        The core-boundary path uses this: the document is part of the input, so the engine never
        reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        raw = raw or {}
        cycle = int(raw.get("cycle_weeks", 0))
        raw_weeks = raw.get("weeks") or {}
        weeks: dict[int, Mapping[str, str]] = {}
        for key, plan in raw_weeks.items():
            week = int(key)
            if not 1 <= week <= cycle:
                raise UndulationError(f"week {week} is outside a {cycle}-week cycle")
            layers = {str(k): str(v) for k, v in (plan or {}).items()}
            bad = set(layers) - {"main", "accessory"}
            if bad:
                raise UndulationError(f"week {week} has unknown layers {sorted(bad)}")
            weeks[week] = MappingProxyType(layers)
        fallbacks = raw.get("fallback_schemes")
        if not isinstance(fallbacks, Mapping):
            raise UndulationError(
                "undulation document is missing fallback_schemes; the fallback "
                "scheme names are YAML-owned with no code default"
            )
        fallback_main = fallbacks.get("main")
        fallback_accessory = fallbacks.get("accessory")
        if not isinstance(fallback_main, str) or not fallback_main.strip():
            raise UndulationError(
                "undulation.fallback_schemes.main must be a non-empty string"
            )
        if not isinstance(fallback_accessory, str) or not fallback_accessory.strip():
            raise UndulationError(
                "undulation.fallback_schemes.accessory must be a non-empty string"
            )
        return cls(
            enabled=bool(raw.get("enabled", False)),
            cycle_weeks=cycle,
            weeks=MappingProxyType(weeks),
            fallback_main=fallback_main,
            fallback_accessory=fallback_accessory,
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> Undulation:
        source = config_io.document_path("undulation") if path is None else Path(path)
        if not source.exists():
            return cls(enabled=False, cycle_weeks=0, weeks=MappingProxyType({}))
        raw, _loaded = config_io.load_yaml("undulation", source)
        return cls.from_document(raw)

"""Ordinal exercise-tax metadata for selection suggestions.

The values are config assumptions, not measurements. Unknown metadata never counts as
"lower tax"; this module only compares configured values.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from strength_coach.utils import config_io


@dataclass(frozen=True)
class Tax:
    """Selection-tax components explaining an exercise's ranking adjustment."""

    axial: int
    systemic: int
    skill: int
    rom: int

    def as_dict(self) -> dict:
        return {
            "axial": self.axial, "systemic": self.systemic,
            "skill": self.skill, "rom": self.rom,
        }

    def mandatory(self, essential: bool) -> tuple[int, int, int]:
        if essential:
            return (self.axial, self.systemic, self.skill)
        return (self.axial, self.skill)

    @property
    def high(self) -> bool:
        return self.axial >= 2 or self.systemic >= 3 or self.skill >= 3


@dataclass(frozen=True)
class TaxConfig:
    """Settings for computing and presenting exercise-selection taxes."""

    exercises: dict[str, Tax]
    source_path: Path = Path()

    @classmethod
    def from_document(cls, raw: Mapping[str, Any] | None, *, source: Path | None = None) -> TaxConfig:
        """Build from an already-parsed document.

        The core-boundary path uses this: the document is part of the input, so the engine never
        reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        out = {}
        for exercise_id, values in ((raw or {}).get("exercises") or {}).items():
            try:
                tax = Tax(
                    axial=int(values["axial"]), systemic=int(values["systemic"]),
                    skill=int(values["skill"]), rom=int(values["rom"]),
                )
            except (KeyError, TypeError, ValueError):
                continue
            if all(1 <= value <= 3 for value in tax.as_dict().values()):
                out[str(exercise_id)] = tax
        return cls(out, source or Path())

    @classmethod
    def load(cls, path: str | Path | None = None) -> TaxConfig:
        source = config_io.document_path("selection_tax") if path is None else Path(path)
        if not source.exists():
            return cls({}, source)
        raw, _loaded = config_io.load_yaml("selection_tax", source)
        return cls.from_document(raw or {}, source=source)

    def for_exercise(self, exercise_id: str) -> Tax | None:
        return self.exercises.get(str(exercise_id))


def lower_tax(
    current: Tax | None, candidate: Tax | None, *, essential: bool,
) -> tuple[bool, str]:
    """True when candidate is no worse on mandatory axes and better on at least one."""
    if current is None or candidate is None:
        return False, "tax metadata unknown"
    left = current.mandatory(essential)
    right = candidate.mandatory(essential)
    if any(r > left_value for left_value, r in zip(left, right, strict=False)):
        return False, "candidate is not lower-tax on a mandatory axis"
    if not any(r < left_value for left_value, r in zip(left, right, strict=False)):
        return False, "candidate is not lower on any mandatory axis"
    rom = ""
    if candidate.rom > current.rom:
        rom = "; ROM is larger and should be reviewed"
    return True, "lower axial/systemic/skill load" + rom

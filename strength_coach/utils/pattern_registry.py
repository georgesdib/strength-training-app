"""Pattern registry: coarse families and global per-pattern enablement.

Fine taxonomy patterns stay the history/analytics/injury labels. This registry
adds exactly two things per pattern: its coarse ``family`` (the eligibility /
coverage / grouping layer) and an ``enabled`` flag. A disabled pattern is not
eligible anywhere; enablement is a runtime filter, so toggling it never
requires regenerating the candidate catalogue.

The document also owns the power-work policy that used to be compiled into
the prescriber/exporter: a pattern is power work exactly when its YAML
``family`` is ``power`` (``is_power_pattern``), and ``quality_stop_default``
is the stop-rule wording for power work rebuilt outside a template slot
(template slots carry their own per-slot wording). Code compiles in no
pattern set and no fallback wording.

Validation fails loudly: every taxonomy pattern must have exactly one entry,
unknown patterns are rejected, every family must be non-empty, and
``quality_stop_default`` must be a non-empty string. Silently dropping a
pattern would make exercises unreachable without anyone noticing.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from strength_coach.utils import config_io, exercises

SUPPORTED_SCHEMA_VERSIONS = ("1.0.0",)


class PatternRegistryError(ValueError):
    """The pattern registry is malformed or disagrees with the taxonomy."""

    code = "config.patterns"


@dataclass(frozen=True)
class PatternEntry:
    """One fine pattern's family and enablement."""

    pattern: str
    family: str
    enabled: bool


@dataclass(frozen=True)
class PatternRegistry:
    """Validated family/enablement view over every taxonomy pattern."""

    entries: Mapping[str, PatternEntry]
    #: Stop-rule wording for power-family work with no template slot of
    #: its own (``quality_stop_default`` in the YAML document).
    quality_stop_default: str

    @classmethod
    def from_document(
        cls,
        document: Mapping[str, Any] | None,
        *,
        entities: Mapping[str, Any] | None = None,
    ) -> PatternRegistry:
        """Validate a parsed registry document against the taxonomy patterns."""
        if document is None:
            raise PatternRegistryError("patterns: document is missing")
        if not isinstance(document, Mapping):
            raise PatternRegistryError("patterns: top level must be a mapping")
        unknown = sorted(
            set(document) - {"schema_version", "patterns", "quality_stop_default"}
        )
        if unknown:
            raise PatternRegistryError(f"patterns: unknown keys {unknown}")
        version = str(document.get("schema_version", "unversioned"))
        if version not in SUPPORTED_SCHEMA_VERSIONS:
            raise PatternRegistryError(
                f"patterns: unsupported schema {version!r}; "
                f"supported: {SUPPORTED_SCHEMA_VERSIONS}"
            )
        quality_stop_default = document.get("quality_stop_default")
        if (
            not isinstance(quality_stop_default, str)
            or not quality_stop_default.strip()
        ):
            raise PatternRegistryError(
                "patterns: quality_stop_default must be a non-empty string"
            )
        body = document.get("patterns")
        if not isinstance(body, Mapping):
            raise PatternRegistryError("patterns: 'patterns' must be a mapping")
        known = taxonomy_patterns(entities)
        entries: dict[str, PatternEntry] = {}
        for raw_pattern, raw_entry in body.items():
            pattern = str(raw_pattern)
            if pattern not in known:
                raise PatternRegistryError(f"patterns: unknown taxonomy pattern {pattern!r}")
            if pattern in entries:
                raise PatternRegistryError(f"patterns: duplicate pattern {pattern!r}")
            if not isinstance(raw_entry, Mapping):
                raise PatternRegistryError(f"patterns.{pattern}: entry must be a mapping")
            extra = sorted(set(raw_entry) - {"family", "enabled"})
            if extra:
                raise PatternRegistryError(f"patterns.{pattern}: unknown keys {extra}")
            family = raw_entry.get("family")
            if not isinstance(family, str) or not family.strip():
                raise PatternRegistryError(
                    f"patterns.{pattern}: family must be a non-empty string"
                )
            enabled = raw_entry.get("enabled")
            if not isinstance(enabled, bool):
                raise PatternRegistryError(f"patterns.{pattern}: enabled must be a boolean")
            entries[pattern] = PatternEntry(
                pattern=pattern, family=family.strip(), enabled=enabled
            )
        missing = sorted(known - set(entries))
        if missing:
            raise PatternRegistryError(
                f"patterns: missing registry entries for taxonomy patterns {missing}"
            )
        return cls(
            entries=MappingProxyType(entries),
            quality_stop_default=quality_stop_default.strip(),
        )

    @classmethod
    def load(
        cls,
        path: str | Path | None = None,
        *,
        entities: Mapping[str, Any] | None = None,
    ) -> PatternRegistry:
        """Load and validate the shipped registry document."""
        document, _source = config_io.load_yaml("patterns", path)
        return cls.from_document(document or {}, entities=entities)

    def family_of(self, pattern: str) -> str | None:
        entry = self.entries.get(pattern)
        return entry.family if entry is not None else None

    def is_power_pattern(self, pattern: str | None) -> bool:
        """Power work is the YAML ``power`` family, nothing compiled in.

        Moving a pattern into or out of that family in
        ``config/patterns.v1.yaml`` is the whole policy change; an
        unknown/absent pattern is not power work.
        """
        return pattern is not None and self.family_of(str(pattern)) == "power"

    def is_enabled(self, pattern: str | None) -> bool:
        """Unknown/absent patterns are not enabled: fail closed, never silently pass."""
        if pattern is None:
            return False
        entry = self.entries.get(str(pattern))
        return bool(entry and entry.enabled)

    def exercise_enabled(
        self, exercise_id: str, entities: Mapping[str, Any]
    ) -> bool:
        pattern = (entities.get(exercise_id) or {}).get("pattern")
        return self.is_enabled(str(pattern)) if pattern else False

    def disabled_patterns(self) -> tuple[str, ...]:
        return tuple(sorted(p for p, e in self.entries.items() if not e.enabled))

    def families(self) -> tuple[str, ...]:
        return tuple(sorted({e.family for e in self.entries.values()}))

    def patterns_in_family(self, family: str) -> tuple[str, ...]:
        return tuple(
            sorted(p for p, e in self.entries.items() if e.family == family)
        )

    def enabled_patterns_in_family(self, family: str) -> tuple[str, ...]:
        return tuple(
            p for p in self.patterns_in_family(family) if self.is_enabled(p)
        )


def taxonomy_patterns(entities: Mapping[str, Any] | None = None) -> set[str]:
    """Every fine pattern value present in the taxonomy."""
    source = entities if entities is not None else exercises.taxonomy().entities
    return {
        str(entity["pattern"])
        for entity in source.values()
        if isinstance(entity, Mapping) and entity.get("pattern")
    }


def registry_from_config(
    document: Mapping[str, Any] | None,
    *,
    entities: Mapping[str, Any] | None = None,
) -> PatternRegistry:
    """Registry from a gathered config document; absent means load the shipped file.

    Old saved input documents predate the registry field. For those, the shipped
    file is the only honest source; a gathered document always carries its own.
    """
    if document is None:
        return PatternRegistry.load(entities=entities)
    return PatternRegistry.from_document(document, entities=entities)

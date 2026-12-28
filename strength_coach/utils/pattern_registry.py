"""Pattern registry: per-pattern enablement, power-work policy, volume key.

Fine taxonomy patterns stay the history/analytics/injury labels. This registry
adds an ``enabled`` flag and the explicit ``power_patterns`` policy. A disabled
pattern is not eligible anywhere; enablement is a runtime filter, so toggling it
never requires regenerating the candidate catalogue.

The document owns power-work classification that used to be compiled into the
prescriber/exporter: a pattern is power work exactly when it appears in
``power_patterns`` (``is_power_pattern``), and ``quality_stop_default`` is the
stop-rule wording for power work rebuilt outside a template slot (template slots
carry their own per-slot wording). Code compiles in no pattern set and no
fallback wording.

Validation fails loudly: every taxonomy pattern must have exactly one entry,
unknown patterns are rejected, ``power_patterns`` must name registered patterns,
``quality_stop_default`` must be a non-empty string, and every entry must state
its ``volume_key`` explicitly. Silently dropping a pattern would make exercises
unreachable without anyone noticing, and a missing volume key must never fall
back to an identity mapping compiled into code (issue #113 stage 2).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Any

from strength_coach.utils import config_io, exercises

SUPPORTED_SCHEMA_VERSIONS = ("2.0.0",)


class PatternRegistryError(ValueError):
    """The pattern registry is malformed or disagrees with the taxonomy."""

    code = "config.patterns"


@dataclass(frozen=True)
class PatternEntry:
    """One fine pattern's enablement, power classification and volume key."""

    pattern: str
    enabled: bool
    power: bool
    #: Volume target key this pattern's sets count toward (config-owned).
    volume_key: str


@dataclass(frozen=True)
class PatternRegistry:
    """Validated enablement/power view over every taxonomy pattern."""

    entries: Mapping[str, PatternEntry]
    #: Stop-rule wording for power work with no template slot of its own.
    quality_stop_default: str
    #: Explicit power-work pattern classification from YAML.
    power_patterns: tuple[str, ...]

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
            set(document)
            - {"schema_version", "patterns", "quality_stop_default", "power_patterns"}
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
        raw_power = document.get("power_patterns")
        if not isinstance(raw_power, (list, tuple)):
            raise PatternRegistryError("patterns: power_patterns must be a list")
        power_patterns: list[str] = []
        for item in raw_power:
            if not isinstance(item, str) or not item.strip():
                raise PatternRegistryError(
                    "patterns: power_patterns entries must be non-empty strings"
                )
            text = item.strip()
            if text in power_patterns:
                raise PatternRegistryError(
                    f"patterns: duplicate power pattern {text!r}"
                )
            power_patterns.append(text)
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
            extra = sorted(set(raw_entry) - {"enabled", "volume_key"})
            if extra:
                raise PatternRegistryError(f"patterns.{pattern}: unknown keys {extra}")
            enabled = raw_entry.get("enabled")
            if not isinstance(enabled, bool):
                raise PatternRegistryError(f"patterns.{pattern}: enabled must be a boolean")
            volume_key = raw_entry.get("volume_key")
            if not isinstance(volume_key, str) or not volume_key.strip():
                raise PatternRegistryError(
                    f"patterns.{pattern}: volume_key must be a non-empty string; "
                    "the pattern -> volume target key mapping is config-owned "
                    "and has no code default"
                )
            entries[pattern] = PatternEntry(
                pattern=pattern,
                enabled=enabled,
                power=pattern in power_patterns,
                volume_key=volume_key.strip(),
            )
        missing = sorted(known - set(entries))
        if missing:
            raise PatternRegistryError(
                f"patterns: missing registry entries for taxonomy patterns {missing}"
            )
        unknown_power = sorted(set(power_patterns) - set(entries))
        if unknown_power:
            raise PatternRegistryError(
                f"patterns: power_patterns has unknown patterns {unknown_power}"
            )
        return cls(
            entries=MappingProxyType(entries),
            quality_stop_default=quality_stop_default.strip(),
            power_patterns=tuple(power_patterns),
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

    def is_power_pattern(self, pattern: str | None) -> bool:
        """Power work is the YAML ``power_patterns`` classification, nothing compiled in.

        Moving a pattern into or out of that list in
        ``config/patterns.v1.yaml`` is the whole policy change; an
        unknown/absent pattern is not power work.
        """
        if pattern is None:
            return False
        entry = self.entries.get(str(pattern))
        return bool(entry and entry.power)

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

    def volume_keys(self) -> Mapping[str, str]:
        """The full configured pattern -> volume target key mapping."""
        return MappingProxyType(
            {pattern: entry.volume_key for pattern, entry in self.entries.items()}
        )

    def volume_key(self, pattern: str) -> str:
        """The configured volume target key for a registered pattern.

        Fail fast: an unregistered pattern has no mapping, and inventing
        an identity key in code would silently move its sets into a
        ledger group nobody configured.
        """
        entry = self.entries.get(str(pattern))
        if entry is None:
            raise PatternRegistryError(
                f"patterns: no volume_key mapping for unregistered pattern {pattern!r}"
            )
        return entry.volume_key

    def disabled_patterns(self) -> tuple[str, ...]:
        return tuple(sorted(p for p, e in self.entries.items() if not e.enabled))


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


def volume_keys_from_document(
    document: Mapping[str, Any] | None,
) -> Mapping[str, str]:
    """Extract the pattern -> volume_key mapping from a registry document.

    No taxonomy read: callers that hold only the gathered document (the
    volume config on a document build) get the mapping without touching
    the config directory. Full registry validation (every taxonomy
    pattern present, no unknowns) stays with `PatternRegistry`; here a
    missing/blank `volume_key` still fails fast, never identity.
    """
    if document is None:
        raise PatternRegistryError("patterns: document is missing")
    body = document.get("patterns")
    if not isinstance(body, Mapping):
        raise PatternRegistryError("patterns: 'patterns' must be a mapping")
    keys: dict[str, str] = {}
    for raw_pattern, raw_entry in body.items():
        pattern = str(raw_pattern)
        if not isinstance(raw_entry, Mapping):
            raise PatternRegistryError(f"patterns.{pattern}: entry must be a mapping")
        volume_key = raw_entry.get("volume_key")
        if not isinstance(volume_key, str) or not volume_key.strip():
            raise PatternRegistryError(
                f"patterns.{pattern}: volume_key must be a non-empty string; "
                "the pattern -> volume target key mapping is config-owned "
                "and has no code default"
            )
        keys[pattern] = volume_key.strip()
    return dict(keys)

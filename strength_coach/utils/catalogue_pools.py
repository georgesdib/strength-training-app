"""Structured candidate pools: explicit exercises plus family expansion.

Pool schema (no list-only compatibility form)::

    pools:
      core_family:
        exercises: [ab_wheel]   # optional explicit ordered entries
        families: [core]        # add every exercise in these families

Expansion order is deterministic and documented: explicit ``exercises`` in
config order first, then family-derived members ordered by
``(pattern, exercise_id)``, deduplicated keeping first occurrence. Callers
prepend template defaults/variants ahead of the expanded pool. Enablement is
a runtime filter applied by the generator, not baked into expansion, so
toggling a pattern never requires regenerating the catalogue.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from strength_coach.utils import pattern_registry


class CataloguePoolError(ValueError):
    """A candidate pool does not match the structured schema."""

    code = "config.catalogue_pool"


@dataclass(frozen=True)
class CataloguePool:
    """One structured pool definition."""

    name: str
    exercises: tuple[str, ...] = ()
    families: tuple[str, ...] = ()


def parse_pool(name: str, value: Any) -> CataloguePool:
    """Validate one pool; the old list-only form is rejected, not shimmed."""
    if isinstance(value, (list, tuple)):
        raise CataloguePoolError(
            f"pools.{name}: list-only pools are no longer supported; "
            "use {exercises: [...], families: [...]}"
        )
    if not isinstance(value, Mapping):
        raise CataloguePoolError(f"pools.{name}: pool must be a mapping")
    unknown = sorted(set(value) - {"exercises", "families"})
    if unknown:
        raise CataloguePoolError(f"pools.{name}: unknown keys {unknown}")
    exercises = _string_list(value.get("exercises"), f"pools.{name}.exercises")
    families = _string_list(value.get("families"), f"pools.{name}.families")
    if not exercises and not families:
        raise CataloguePoolError(
            f"pools.{name}: pool needs exercises and/or families"
        )
    return CataloguePool(name=name, exercises=exercises, families=families)


def _string_list(value: Any, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise CataloguePoolError(f"{where}: expected a list")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise CataloguePoolError(f"{where}: entries must be non-empty strings")
        if item.strip() in out:
            raise CataloguePoolError(f"{where}: duplicate entry {item!r}")
        out.append(item.strip())
    return tuple(out)


def parse_pools(document: Mapping[str, Any]) -> dict[str, CataloguePool]:
    """Every pool in a catalogue document, validated."""
    body = document.get("pools") or {}
    if not isinstance(body, Mapping):
        raise CataloguePoolError("pools: must be a mapping")
    return {str(name): parse_pool(str(name), value) for name, value in body.items()}


def expand_pool(
    pool: CataloguePool,
    *,
    entities: Mapping[str, Any],
    registry: pattern_registry.PatternRegistry,
) -> tuple[str, ...]:
    """Explicit entries, then family members by (pattern, exercise_id), deduped."""
    known_families = set(registry.families())
    for family in pool.families:
        if family not in known_families:
            raise CataloguePoolError(
                f"pools.{pool.name}: unknown family {family!r}; "
                f"known: {sorted(known_families)}"
            )
    for exercise_id in pool.exercises:
        if exercise_id not in entities:
            raise CataloguePoolError(
                f"pools.{pool.name}: unknown exercise {exercise_id!r}"
            )
    family_patterns = {
        pattern
        for family in pool.families
        for pattern in registry.patterns_in_family(family)
    }
    derived = sorted(
        (
            (str(entity["pattern"]), exercise_id)
            for exercise_id, entity in entities.items()
            if isinstance(entity, Mapping)
            and str(entity.get("pattern")) in family_patterns
        )
    )
    ordered = list(pool.exercises) + [exercise_id for _pattern, exercise_id in derived]
    return tuple(dict.fromkeys(ordered))


def expanded_pools(
    document: Mapping[str, Any],
    *,
    entities: Mapping[str, Any],
    registry: pattern_registry.PatternRegistry,
) -> dict[str, tuple[str, ...]]:
    """All pools expanded to candidate lists."""
    return {
        name: expand_pool(pool, entities=entities, registry=registry)
        for name, pool in parse_pools(document).items()
    }

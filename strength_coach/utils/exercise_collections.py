"""Exercise collections: the single source of candidate membership.

Schema (in ``config/catalogue.v1.yaml``)::

    collections:
      squat_main:
        role: primary
        selector: {patterns: [squat], session_role: primary}
        members: [ssb_squat, competition_squat, ...]  # explicit, ordered
      accessory_row:
        role: accessory
        members: [dumbbell_row, ...]  # curated delta, no selector

``members`` is the ordered candidate list the resolver consumes. A selector
(patterns and/or pattern families, plus an optional taxonomy
``session_roles`` filter) must expand to exactly the same set. That makes the
selector a checked statement of *why* those exercises are eligible without
silently widening a pool when a pattern gains a new exercise: the edit fails
validation until ``members`` is deliberately updated. Collections without a
selector are genuine curated deltas whose pattern contains exercises that
were not previously eligible.

Roles are slot eligibility, distinct from taxonomy ``main_lift`` (tracked
reference lifts), ``primary_compound`` (heavy/effort classification) and the
slot-level ``essential`` retention flag. ``primary`` is the session's main
slot, ``support`` an essential secondary slot, ``accessory`` optional work
and ``power`` quality-limited power work. Taxonomy ``session_roles`` carries
only ``primary``/``support`` eligibility; an exercise may hold both.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from strength_coach.utils import pattern_registry

COLLECTION_ROLES = ("primary", "support", "accessory", "power")
SESSION_ROLES = ("primary", "support")
SUPPORTED_SCHEMA_VERSIONS = ("2.0.0",)


class CollectionError(ValueError):
    """A collection definition is malformed or contradicts the taxonomy."""

    code = "config.collections"


@dataclass(frozen=True)
class CollectionSelector:
    """Pattern/family selector with an optional session-role filter."""

    patterns: tuple[str, ...] = ()
    families: tuple[str, ...] = ()
    session_role: str | None = None


@dataclass(frozen=True)
class ExerciseCollection:
    """One named, ordered candidate collection."""

    name: str
    role: str
    members: tuple[str, ...]
    selector: CollectionSelector | None = None


@dataclass(frozen=True)
class Collections:
    """Validated collections keyed by name."""

    by_name: Mapping[str, ExerciseCollection]

    def __contains__(self, name: object) -> bool:
        return name in self.by_name

    def __iter__(self):
        return iter(self.by_name)

    def __len__(self) -> int:
        return len(self.by_name)

    def get(self, name: str) -> ExerciseCollection | None:
        return self.by_name.get(name)

    def members(self, name: str) -> tuple[str, ...]:
        collection = self.by_name.get(name)
        if collection is None:
            raise CollectionError(f"unknown collection {name!r}")
        return collection.members

    def digest(self) -> str:
        """Content digest; member order and selector are semantically relevant."""
        payload = {
            name: {
                "role": collection.role,
                "members": list(collection.members),
                "selector": (
                    {
                        "patterns": list(collection.selector.patterns),
                        "families": list(collection.selector.families),
                        "session_role": collection.selector.session_role,
                    }
                    if collection.selector is not None
                    else None
                ),
            }
            for name, collection in sorted(self.by_name.items())
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _string_list(value: Any, where: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)):
        raise CollectionError(f"{where}: expected a list")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise CollectionError(f"{where}: entries must be non-empty strings")
        text = item.strip()
        if text in out:
            raise CollectionError(f"{where}: duplicate entry {text!r}")
        out.append(text)
    return tuple(out)


def session_roles_of(entity: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Validated taxonomy session-role tags for one entity (may be empty)."""
    raw = (entity or {}).get("session_roles")
    if raw is None:
        return ()
    roles = _string_list(raw, "session_roles")
    unknown = sorted(set(roles) - set(SESSION_ROLES))
    if unknown:
        raise CollectionError(
            f"session_roles: unknown role(s) {unknown}; expected {list(SESSION_ROLES)}"
        )
    return roles


def _parse_selector(name: str, value: Any) -> CollectionSelector:
    where = f"collections.{name}.selector"
    if not isinstance(value, Mapping):
        raise CollectionError(f"{where}: selector must be a mapping")
    unknown = sorted(set(value) - {"patterns", "families", "session_role"})
    if unknown:
        raise CollectionError(f"{where}: unknown keys {unknown}")
    patterns = _string_list(value.get("patterns"), f"{where}.patterns")
    families = _string_list(value.get("families"), f"{where}.families")
    session_role = value.get("session_role")
    if session_role is not None:
        if session_role not in SESSION_ROLES:
            raise CollectionError(
                f"{where}.session_role must be one of {list(SESSION_ROLES)}"
            )
        session_role = str(session_role)
    if not patterns and not families:
        raise CollectionError(f"{where}: selector needs patterns and/or families")
    return CollectionSelector(
        patterns=patterns, families=families, session_role=session_role
    )


def parse_collection(name: str, value: Any) -> ExerciseCollection:
    """Validate one collection's shape (not yet against the taxonomy)."""
    where = f"collections.{name}"
    if not isinstance(value, Mapping):
        raise CollectionError(f"{where}: collection must be a mapping")
    unknown = sorted(set(value) - {"role", "selector", "members"})
    if unknown:
        raise CollectionError(f"{where}: unknown keys {unknown}")
    role = value.get("role")
    if role not in COLLECTION_ROLES:
        raise CollectionError(f"{where}.role must be one of {list(COLLECTION_ROLES)}")
    members = _string_list(value.get("members"), f"{where}.members")
    if not members:
        raise CollectionError(f"{where}.members: collection must not be empty")
    selector = (
        _parse_selector(name, value["selector"])
        if value.get("selector") is not None
        else None
    )
    return ExerciseCollection(
        name=name, role=str(role), members=members, selector=selector
    )


def selector_expansion(
    collection: ExerciseCollection,
    *,
    entities: Mapping[str, Any],
    registry: pattern_registry.PatternRegistry,
) -> tuple[str, ...]:
    """Exercises the selector matches, ordered by (pattern, exercise_id)."""
    selector = collection.selector
    if selector is None:
        return collection.members
    known_patterns = set(registry.entries)
    for pattern in selector.patterns:
        if pattern not in known_patterns:
            raise CollectionError(
                f"collections.{collection.name}.selector: unknown pattern {pattern!r}"
            )
    known_families = set(registry.families())
    for family in selector.families:
        if family not in known_families:
            raise CollectionError(
                f"collections.{collection.name}.selector: unknown family {family!r}; "
                f"known: {sorted(known_families)}"
            )
    patterns = set(selector.patterns)
    for family in selector.families:
        patterns.update(registry.patterns_in_family(family))
    matched: list[tuple[str, str]] = []
    for exercise_id, entity in entities.items():
        if not isinstance(entity, Mapping):
            continue
        pattern = str(entity.get("pattern") or "")
        if pattern not in patterns:
            continue
        if selector.session_role is not None and selector.session_role not in (
            session_roles_of(entity)
        ):
            continue
        matched.append((pattern, str(exercise_id)))
    return tuple(exercise_id for _pattern, exercise_id in sorted(matched))


def parse_collections(
    document: Mapping[str, Any] | None,
    *,
    entities: Mapping[str, Any] | None = None,
    registry: pattern_registry.PatternRegistry | None = None,
    patterns_document: Mapping[str, Any] | None = None,
) -> Collections:
    """Every collection in a catalogue document, validated.

    With taxonomy entities supplied, members must exist, taxonomy
    ``session_roles`` values must be valid, and a selector must expand to
    exactly the explicit members. Without entities only the shape is checked
    (editor paths that render before the taxonomy is available).
    """
    if document is None:
        raise CollectionError("collections: document is missing")
    if not isinstance(document, Mapping):
        raise CollectionError("collections: top level must be a mapping")
    version = document.get("schema_version")
    if version is not None and str(version) not in SUPPORTED_SCHEMA_VERSIONS:
        raise CollectionError(
            f"collections: unsupported catalogue schema {version!r}; "
            f"supported: {SUPPORTED_SCHEMA_VERSIONS}"
        )
    body = document.get("collections")
    if not isinstance(body, Mapping) or not body:
        raise CollectionError("collections: 'collections' must be a non-empty mapping")
    parsed = {
        str(name): parse_collection(str(name), value)
        for name, value in body.items()
    }
    if entities is not None:
        for exercise_id, entity in entities.items():
            if isinstance(entity, Mapping) and entity.get("session_roles") is not None:
                try:
                    session_roles_of(entity)
                except CollectionError as exc:
                    raise CollectionError(f"taxonomy.{exercise_id}: {exc}") from exc
        resolved_registry = registry or pattern_registry.registry_from_config(
            patterns_document, entities=entities
        )
        for collection in parsed.values():
            for exercise_id in collection.members:
                if exercise_id not in entities:
                    raise CollectionError(
                        f"collections.{collection.name}: unknown exercise {exercise_id!r}"
                    )
            if collection.selector is not None:
                expanded = selector_expansion(
                    collection, entities=entities, registry=resolved_registry
                )
                if set(expanded) != set(collection.members):
                    missing = sorted(set(expanded) - set(collection.members))
                    extra = sorted(set(collection.members) - set(expanded))
                    raise CollectionError(
                        f"collections.{collection.name}: selector expansion does not "
                        f"match members; selector-only {missing}, members-only {extra}. "
                        "Update members deliberately or fix the selector/session_roles; "
                        "membership never widens silently"
                    )
    return Collections(by_name=MappingProxyType(parsed))


def load_collections(
    *,
    entities: Mapping[str, Any] | None = None,
    registry: pattern_registry.PatternRegistry | None = None,
) -> Collections:
    """Load and validate the shipped catalogue collections."""
    from strength_coach.utils import config_io, exercises

    document, _source = config_io.load_yaml("catalogue")
    resolved_entities = (
        entities if entities is not None else exercises.taxonomy().entities
    )
    return parse_collections(
        document or {}, entities=resolved_entities, registry=registry
    )

"""Exercise collections: membership derived from patterns and roles.

Schema (in ``config/catalogue.v1.yaml``)::

    collections:
      squat_main:
        role: primary
        patterns: [squat]
      accessory_row:
        role: accessory
        patterns: [horizontal_pull]

A collection defines only its role and patterns. An exercise belongs to it
when the exercise's taxonomy ``pattern`` is one of those patterns and its
taxonomy ``session_roles`` contains the collection role. Exercises are never
re-listed under a collection, so adding an exercise (or changing its pattern
or session roles) is the single edit that changes membership.

Collection membership is a set. The derived member list is stored in a
canonical order (pattern name, then exercise id) for deterministic output;
candidate ranking is owned by the resolver, not by collection or taxonomy
order. No per-collection candidate ordering lives in configuration.

Roles are slot eligibility, distinct from taxonomy ``main_lift`` (tracked
reference lifts), ``primary_compound`` (heavy/effort classification) and the
slot-level ``essential`` retention flag. ``primary`` is the session's main
slot, ``support`` an essential secondary slot, ``accessory`` optional work
and ``power`` quality-limited power work. An exercise may hold several
session roles and so belong to several collections.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from strength_coach.utils import pattern_registry

COLLECTION_ROLES = ("primary", "support", "accessory", "power")
SESSION_ROLES = COLLECTION_ROLES
SUPPORTED_SCHEMA_VERSIONS = ("2.0.0",)


class CollectionError(ValueError):
    """A collection definition is malformed or contradicts the taxonomy."""

    code = "config.collections"


@dataclass(frozen=True)
class ExerciseCollection:
    """One named collection: role + patterns, with derived membership."""

    name: str
    role: str
    patterns: tuple[str, ...]
    members: tuple[str, ...] = ()


@dataclass(frozen=True)
class Collections:
    """Validated collections keyed by name, membership derived."""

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
        """Content digest over definitions and derived membership."""
        payload = {
            name: {
                "role": collection.role,
                "patterns": list(collection.patterns),
                "members": list(collection.members),
            }
            for name, collection in sorted(self.by_name.items())
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


#: Parsed collections by object identity, scoped to one generation build.
#: The scope keeps the cache from outliving the documents it was built from;
#: entries also hold the source objects so an id cannot be reused while cached.
_PARSE_CACHE: ContextVar[
    dict[tuple[int, int, int, int], tuple[tuple[Any, ...], Collections]] | None
] = ContextVar("collections_parse_cache", default=None)


@contextmanager
def parse_cache_scope() -> Generator[None]:
    """Memoise collection parsing for one build (nested scopes reuse the outer one)."""
    if _PARSE_CACHE.get() is not None:
        yield
        return
    token = _PARSE_CACHE.set({})
    try:
        yield
    finally:
        _PARSE_CACHE.reset(token)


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


def parse_collection(name: str, value: Any) -> ExerciseCollection:
    """Validate one collection definition (role + patterns only)."""
    where = f"collections.{name}"
    if not isinstance(value, Mapping):
        raise CollectionError(f"{where}: collection must be a mapping")
    unknown = sorted(set(value) - {"role", "patterns"})
    if unknown:
        raise CollectionError(
            f"{where}: unknown keys {unknown}; a collection defines only "
            "role and patterns — membership is derived from the taxonomy, "
            "exercises are not listed under a collection"
        )
    role = value.get("role")
    if role not in COLLECTION_ROLES:
        raise CollectionError(f"{where}.role must be one of {list(COLLECTION_ROLES)}")
    patterns = _string_list(value.get("patterns"), f"{where}.patterns")
    if not patterns:
        raise CollectionError(f"{where}.patterns: collection must list patterns")
    return ExerciseCollection(name=name, role=str(role), patterns=patterns)


def derive_members(
    collection: ExerciseCollection,
    *,
    entities: Mapping[str, Any],
    registry: pattern_registry.PatternRegistry,
) -> tuple[str, ...]:
    """Exercises whose pattern matches and whose session_roles hold the role.

    Membership is a set. The tuple is stored in canonical pattern-then-id
    order for deterministic output; the resolver owns selection ordering.
    """
    known_patterns = set(registry.entries)
    for pattern in collection.patterns:
        if pattern not in known_patterns:
            raise CollectionError(
                f"collections.{collection.name}: unknown pattern {pattern!r}"
            )
    patterns = set(collection.patterns)
    matched: list[tuple[str, str]] = []
    for exercise_id, entity in entities.items():
        if not isinstance(entity, Mapping):
            continue
        pattern = str(entity.get("pattern") or "")
        if pattern not in patterns:
            continue
        if collection.role not in session_roles_of(entity):
            continue
        matched.append((pattern, str(exercise_id)))
    matched.sort()
    return tuple(exercise_id for _pattern, exercise_id in matched)


def parse_collections(
    document: Mapping[str, Any] | None,
    *,
    entities: Mapping[str, Any] | None = None,
    registry: pattern_registry.PatternRegistry | None = None,
    patterns_document: Mapping[str, Any] | None = None,
) -> Collections:
    """Every collection in a catalogue document, membership derived.

    Entities default to the shipped taxonomy so membership is always
    derived, never read from the collection definition. A collection that
    derives no members is an error: its patterns/role match nothing. Inside
    `parse_cache_scope` the result is shared for identical source objects
    across one build.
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
    definitions = {
        str(name): parse_collection(str(name), value)
        for name, value in body.items()
    }
    if entities is None:
        from strength_coach.utils import exercises

        entities = exercises.taxonomy().entities
    cache = _PARSE_CACHE.get()
    cache_key: tuple[int, int, int, int] | None = None
    references = (document, entities, registry, patterns_document)
    if cache is not None:
        cache_key = (
            id(document),
            id(entities),
            id(registry),
            id(patterns_document),
        )
        entry = cache.get(cache_key)
        if entry is not None:
            cached_references, cached = entry
            if all(
                cached is actual
                for cached, actual in zip(
                    cached_references, references, strict=True
                )
            ):
                return cached
    for exercise_id, entity in entities.items():
        if isinstance(entity, Mapping) and entity.get("session_roles") is not None:
            try:
                session_roles_of(entity)
            except CollectionError as exc:
                raise CollectionError(f"taxonomy.{exercise_id}: {exc}") from exc
    resolved_registry = registry or pattern_registry.registry_from_config(
        patterns_document, entities=entities
    )
    parsed: dict[str, ExerciseCollection] = {}
    for name, definition in definitions.items():
        members = derive_members(
            definition, entities=entities, registry=resolved_registry
        )
        if not members:
            raise CollectionError(
                f"collections.{name}: patterns {list(definition.patterns)} with "
                f"role {definition.role!r} match no exercise; check the "
                "taxonomy pattern/session_roles tags"
            )
        parsed[name] = ExerciseCollection(
            name=name,
            role=definition.role,
            patterns=definition.patterns,
            members=members,
        )
    result = Collections(by_name=MappingProxyType(parsed))
    if cache is not None and cache_key is not None:
        cache[cache_key] = (references, result)
    return result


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

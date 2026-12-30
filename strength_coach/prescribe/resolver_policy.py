"""Structural resolver policy.

Candidate membership lives in exercise collections
(``config/catalogue.v1.yaml``); template slots reference a collection and
carry a role plus an optional default. This policy owns only required
movement-pattern coverage, redundancy limits and top-set exceptions. Scalar
tunables live in the settings profile. No athlete data belongs in this file.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from strength_coach.prescribe import templates
from strength_coach.utils import config_io, exercise_collections, exercises, yaml_files

SUPPORTED_SCHEMA_VERSIONS = ("2.0.0",)
SESSION_TYPES = templates.SESSION_TYPES


class ResolverPolicyError(ValueError):
    """The resolver policy is malformed or contradicts templates/collections."""

    code = "config.resolver_policy"


@dataclass(frozen=True)
class RedundancyPolicy:
    """Maximum allowed duplicate movement patterns and primary-muscle assignments."""

    max_per_pattern: int
    max_per_primary_muscle: int


@dataclass(frozen=True)
class TopSetPolicy:
    """Lifts eligible for a top set and their configured eligibility exceptions."""

    eligible_lifts: tuple[str, ...]
    exceptions: Mapping[str, str]


@dataclass(frozen=True)
class ResolverPolicy:
    """Validated structural rules used to build and constrain generated sessions."""

    schema_version: str
    required_patterns: Mapping[str, tuple[str, ...]]
    redundancy: RedundancyPolicy
    top_set: TopSetPolicy
    digest: str
    source_path: Path
    collections_digest: str = ""

    @property
    def source_name(self) -> str:
        return self.source_path.name

    @classmethod
    def load(cls, path: str | Path | None = None) -> ResolverPolicy:
        source = config_io.document_path("template_resolver") if path is None else Path(path)
        body = _read_text(source, "resolver policy")
        return cls.from_text(body, source_path=source)

    @classmethod
    def from_text(
        cls,
        body: str,
        *,
        source_path: str | Path = Path("<text>"),
        entities: Mapping[str, Any] | None = None,
        templates_body: str | None = None,
        collections_document: Mapping[str, Any] | None = None,
        patterns_document: Mapping[str, Any] | None = None,
    ) -> ResolverPolicy:
        """Parse a policy document; a document build injects its dependencies.

        With every document injected the parse is a pure function of their
        content, so it is cached by a digest of all of them. Any edit to the
        policy, taxonomy, templates, collections or patterns document changes
        the digest and re-parses; validation errors are not cached. Partial
        injection keeps the uncached path, because missing documents would be
        read from disk inside the parse.
        """
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if entities is None and templates_body is None and collections_document is None:
            return _parse(body, Path(source_path), digest)
        if (
            entities is not None
            and templates_body is not None
            and collections_document is not None
            and patterns_document is not None
        ):
            key = _injected_parse_key(
                body, Path(source_path), entities, templates_body,
                collections_document, patterns_document,
            )
            cached = _INJECTED_PARSE_CACHE.get(key)
            if cached is not None:
                return cached
            policy = _parse_impl(
                body, Path(source_path), digest, entities, templates_body,
                collections_document, patterns_document,
            )
            if len(_INJECTED_PARSE_CACHE) >= 8:
                _INJECTED_PARSE_CACHE.pop(next(iter(_INJECTED_PARSE_CACHE)))
            _INJECTED_PARSE_CACHE[key] = policy
            return policy
        return _parse_impl(
            body, Path(source_path), digest, entities, templates_body,
            collections_document, patterns_document,
        )


# Content-keyed cache for fully-injected parses; see `from_text`.
_INJECTED_PARSE_CACHE: dict[str, ResolverPolicy] = {}


def _content_digest(value: Any) -> str:
    """Digest of a YAML-loaded document, type-tagging non-JSON values."""
    payload = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        default=lambda item: {"__type__": type(item).__name__, "repr": repr(item)},
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _injected_parse_key(
    body: str,
    source_path: Path,
    entities: Mapping[str, Any],
    templates_body: str,
    collections_document: Mapping[str, Any],
    patterns_document: Mapping[str, Any],
) -> str:
    digest = hashlib.sha256()
    for part in (
        body,
        str(source_path),
        templates_body,
        _content_digest(entities),
        _content_digest(collections_document),
        _content_digest(patterns_document),
    ):
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def load_collections(
    collections_document: Mapping[str, Any] | None = None,
    *,
    entities: Mapping[str, Any] | None = None,
    patterns_document: Mapping[str, Any] | None = None,
) -> exercise_collections.Collections:
    """Validated collections from an injected document or the shipped catalogue."""
    if collections_document is None:
        document, _source = config_io.load_yaml("catalogue")
        collections_document = document or {}
    resolved_entities = (
        entities if entities is not None else exercises.taxonomy().entities
    )
    try:
        return exercise_collections.parse_collections(
            collections_document,
            entities=resolved_entities,
            patterns_document=patterns_document,
        )
    except exercise_collections.CollectionError as exc:
        raise ResolverPolicyError(str(exc)) from exc


def collections_digest(
    collections: exercise_collections.Collections,
) -> str:
    """Deterministic digest of collection definitions and derived membership."""
    return collections.digest()


def validate_text(body: str) -> ResolverPolicy:
    """Parse an edited document without requiring it to exist on disk."""
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return _parse(body, Path("<edited>"), digest)


def _read_text(path: Path, where: str) -> str:
    """Read a UTF-8 YAML file and normalise every read failure."""
    try:
        body, _source = config_io.read_text(where, path)
        return body
    except (OSError, UnicodeDecodeError) as exc:
        raise ResolverPolicyError(f"{where}: cannot read {path}: {exc}") from exc


def _load_yaml(body: str, where: str) -> Any:
    """Parse YAML with strict key rules and duplicate-key detection."""
    try:
        node = yaml_files.compose_yaml_text(body)
        if node is not None:
            _check_duplicate_keys(node, where, "")
        return yaml_files.load_yaml_text(body) or {}
    except ResolverPolicyError:
        raise
    except yaml.YAMLError as exc:
        raise ResolverPolicyError(f"{where}: invalid YAML: {exc}") from exc


def _check_duplicate_keys(
    node: Node,
    where: str,
    path: str,
    active: set[int] | None = None,
) -> None:
    """Validate mapping keys and reject recursive aliases."""
    if not isinstance(node, (MappingNode, SequenceNode)):
        return
    if active is None:
        active = set()
    marker = id(node)
    if marker in active:
        raise ResolverPolicyError(
            f"{where}: recursive YAML alias at {path or '<root>'}"
        )
    active.add(marker)
    try:
        if isinstance(node, MappingNode):
            seen: set[str] = set()
            for key_node, value_node in node.value:
                if key_node.value == "<<":
                    child = f"{path}.<<" if path else "<<"
                    raise ResolverPolicyError(
                        f"{where}: YAML merge key '<<' is not allowed at {child}"
                    )
                if not isinstance(key_node, ScalarNode):
                    raise ResolverPolicyError(
                        f"{where}: mapping key at {path or '<root>'} "
                        "must be a scalar string"
                    )
                if key_node.tag != "tag:yaml.org,2002:str":
                    raise ResolverPolicyError(
                        f"{where}: mapping key {key_node.value!r} at "
                        f"{path or '<root>'} must be a string "
                        f"(got {key_node.tag})"
                    )
                key = str(key_node.value)
                child = f"{path}.{key}" if path else key
                if key in seen:
                    raise ResolverPolicyError(f"{where}: duplicate key {child!r}")
                seen.add(key)
                _check_duplicate_keys(value_node, where, child, active)
        else:
            for index, child_node in enumerate(node.value):
                _check_duplicate_keys(child_node, where, f"{path}[{index}]", active)
    finally:
        active.remove(marker)


@lru_cache(maxsize=8)
def _parse(body: str, source_path: Path, digest: str) -> ResolverPolicy:
    """Parse one policy document with shipped dependencies, cached by content."""
    return _parse_impl(body, source_path, digest, None, None, None)


def _parse_impl(
    body: str,
    source_path: Path,
    digest: str,
    entities: Mapping[str, Any] | None,
    templates_body: str | None = None,
    collections_document: Mapping[str, Any] | None = None,
    patterns_document: Mapping[str, Any] | None = None,
) -> ResolverPolicy:
    """Parse one policy document, rejecting unknown keys before they do nothing."""
    raw = _load_yaml(body, source_path.name)
    if not isinstance(raw, Mapping):
        raise ResolverPolicyError(f"{source_path.name}: top level must be a mapping")
    _unknown_keys(
        raw,
        {"schema_version", "required_patterns", "redundancy", "top_set"},
        source_path.name,
    )
    schema_version = str(raw.get("schema_version", "unversioned"))
    if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        raise ResolverPolicyError(
            f"{source_path.name}: unsupported schema {schema_version!r}; "
            f"supported: {SUPPORTED_SCHEMA_VERSIONS}"
        )
    resolved_entities = (
        entities if entities is not None else exercises.taxonomy().entities
    )
    collections = load_collections(
        collections_document,
        entities=resolved_entities,
        patterns_document=patterns_document,
    )
    templates_by_session = _templates_by_session(
        templates_body,
        collections_document=collections_document,
        entities=resolved_entities,
        patterns_document=patterns_document,
    )
    required = _required_patterns(
        raw.get("required_patterns"), source_path.name, resolved_entities
    )
    _validate_required_coverage(
        required, templates_by_session, resolved_entities, source_path.name
    )
    redundancy = _redundancy(raw.get("redundancy"), source_path.name)
    top_set = _top_set(raw.get("top_set"), source_path.name, resolved_entities)
    return ResolverPolicy(
        schema_version=schema_version,
        required_patterns=MappingProxyType(dict(required)),
        redundancy=redundancy,
        top_set=top_set,
        digest=digest,
        source_path=source_path,
        collections_digest=collections.digest(),
    )


def _validate_required_coverage(
    required: Mapping[str, tuple[str, ...]],
    templates_by_session: Mapping[str, templates.SessionTemplate],
    entities: Mapping[str, Any],
    where: str,
) -> None:
    """Every required pattern must be reachable through a referenced collection."""
    for session_type in SESSION_TYPES:
        reachable = {
            str(entities[exercise_id].get("pattern"))
            for slot in templates_by_session[session_type].slots
            if not slot.power
            for exercise_id in slot.members
            if entities.get(exercise_id, {}).get("pattern")
        }
        missing = [pattern for pattern in required[session_type] if pattern not in reachable]
        if missing:
            raise ResolverPolicyError(
                f"{where}: required_patterns.{session_type} not reachable through "
                f"any referenced collection: {missing}"
            )


def _required_patterns(
    value: Any, where: str, entities: Mapping[str, Any] | None = None
) -> dict[str, tuple[str, ...]]:
    body = _mapping(value, f"{where}: required_patterns")
    if set(body) != set(SESSION_TYPES):
        raise ResolverPolicyError(
            f"{where}: required_patterns must define exactly {SESSION_TYPES}; "
            f"got {sorted(body)}"
        )
    known = _known_patterns(entities)
    return {
        session_type: _pattern_list(
            body.get(session_type), f"{where}: required_patterns.{session_type}", known
        )
        for session_type in SESSION_TYPES
    }


def _redundancy(value: Any, where: str) -> RedundancyPolicy:
    body = _mapping(value, f"{where}: redundancy")
    _unknown_keys(
        body, {"max_per_pattern", "max_per_primary_muscle"}, f"{where}: redundancy"
    )
    return RedundancyPolicy(
        max_per_pattern=_positive_int(
            body.get("max_per_pattern", 2), f"{where}: redundancy.max_per_pattern"
        ),
        max_per_primary_muscle=_positive_int(
            body.get("max_per_primary_muscle", 2),
            f"{where}: redundancy.max_per_primary_muscle",
        ),
    )


def _top_set(
    value: Any, where: str, entities: Mapping[str, Any] | None = None
) -> TopSetPolicy:
    body = _mapping(value, f"{where}: top_set")
    _unknown_keys(body, {"exceptions"}, f"{where}: top_set")
    entities = entities if entities is not None else exercises.taxonomy().entities
    # Eligibility is the taxonomy primary-compound property; there is no second ID list.
    # The session's primary-slot check in top_set.plan_top_set still narrows it.
    eligible = tuple(
        sorted(
            exercise_id
            for exercise_id, entity in entities.items()
            if entity.get("primary_compound")
        )
    )
    exceptions_body = _mapping(body.get("exceptions", {}), f"{where}: top_set.exceptions")
    exceptions: dict[str, str] = {}
    for exercise_id, reason in exceptions_body.items():
        exercise = str(exercise_id)
        if exercise not in entities:
            raise ResolverPolicyError(
                f"{where}: top_set.exceptions has unknown exercise {exercise!r}"
            )
        exceptions[exercise] = _non_empty_str(
            reason, f"{where}: top_set.exceptions.{exercise}"
        )
    return TopSetPolicy(
        eligible_lifts=eligible,
        exceptions=MappingProxyType(dict(exceptions)),
    )


def _pattern_list(value: Any, where: str, known: set[str]) -> tuple[str, ...]:
    if value is None:
        raise ResolverPolicyError(f"{where}: expected a non-empty list")
    if not isinstance(value, (list, tuple)):
        raise ResolverPolicyError(f"{where}: expected a list")
    if not value:
        raise ResolverPolicyError(f"{where}: expected a non-empty list")
    out: list[str] = []
    for item in value:
        pattern = _non_empty_str(item, where)
        if pattern not in known:
            raise ResolverPolicyError(f"{where}: unknown taxonomy pattern {pattern!r}")
        if pattern in out:
            raise ResolverPolicyError(f"{where}: duplicate pattern {pattern!r}")
        out.append(pattern)
    return tuple(out)


def _known_patterns(entities: Mapping[str, Any] | None = None) -> set[str]:
    entities = entities if entities is not None else exercises.taxonomy().entities
    return {
        str(entity["pattern"])
        for entity in entities.values()
        if entity.get("pattern")
    }


def _templates_by_session(
    templates_body: str | None = None,
    *,
    collections_document: Mapping[str, Any] | None = None,
    entities: Mapping[str, Any] | None = None,
    patterns_document: Mapping[str, Any] | None = None,
) -> dict[str, templates.SessionTemplate]:
    """The four templates with collection membership resolved."""
    if templates_body is None:
        return {session: templates.SessionTemplate.load(session) for session in SESSION_TYPES}
    if collections_document is None:
        document, _source = config_io.load_yaml("catalogue")
        collections_document = document or {}
    try:
        return {
            session: templates.SessionTemplate.from_document(
                session,
                templates_body,
                collections_document=collections_document,
                entities=entities,
                patterns_document=patterns_document,
            )
            for session in SESSION_TYPES
        }
    except templates.TemplateError as exc:
        raise ResolverPolicyError(str(exc)) from exc


def _mapping(value: Any, where: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ResolverPolicyError(f"{where}: expected a mapping")
    return value


def _unknown_keys(body: Mapping[str, Any], allowed: set[str], where: str) -> None:
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise ResolverPolicyError(f"{where}: unknown keys {unknown}")


def _non_empty_str(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ResolverPolicyError(f"{where}: expected a non-empty string")
    return value.strip()


def _positive_int(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ResolverPolicyError(f"{where}: expected a positive integer")
    return value

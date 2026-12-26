"""Structural resolver policy (Step 1).

The policy file owns the generator's structure: candidate source, required/allowed movement
patterns, redundancy limits and top-set eligibility. Scalar tunables live in the settings
profile. Keeping them separate avoids two competing homes for the same value.

This module only loads and validates the policy. It does not generate a session; that is
Step 2. No athlete data belongs in this file.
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
from strength_coach.utils import config_io, exercises, pattern_registry

SUPPORTED_SCHEMA_VERSIONS = ("1.0.0",)
CANDIDATE_MODES = ("reference",)
SESSION_TYPES = templates.SESSION_TYPES


class ResolverPolicyError(ValueError):
    """The resolver policy is malformed or contradicts the blueprint/taxonomy."""

    code = "config.resolver_policy"


@dataclass(frozen=True)
class CandidateCatalogue:
    """Configured source mode and repository path for resolver candidates."""

    mode: str
    path: str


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
    candidate_catalogue: CandidateCatalogue
    required_patterns: Mapping[str, tuple[str, ...]]
    allowed_patterns: Mapping[str, tuple[str, ...]]
    allowed_families: Mapping[str, tuple[str, ...]]
    slot_pools: Mapping[str, Mapping[str, tuple[str, ...]]]
    redundancy: RedundancyPolicy
    top_set: TopSetPolicy
    digest: str
    source_path: Path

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
        catalogue_document: Mapping[str, Any] | None = None,
        patterns_document: Mapping[str, Any] | None = None,
    ) -> ResolverPolicy:
        """Parse a policy document; a document build injects taxonomy, templates and catalogue.

        With every document injected the parse is a pure function of
        their content, so it is cached by a digest of all of them
        (issue #80 exporter optimisation: this re-parsed YAML on every
        build in a long-lived process). Any edit to the policy,
        taxonomy, templates, catalogue or patterns document changes
        the digest and re-parses; validation errors are not cached.
        Partial injection keeps the uncached path, because the missing
        documents would be read from disk inside the parse.
        """
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        if entities is None and templates_body is None and catalogue_document is None:
            return _parse(body, Path(source_path), digest)
        if (
            entities is not None
            and templates_body is not None
            and catalogue_document is not None
            and patterns_document is not None
        ):
            key = _injected_parse_key(
                body, Path(source_path), entities, templates_body,
                catalogue_document, patterns_document,
            )
            cached = _INJECTED_PARSE_CACHE.get(key)
            if cached is not None:
                return cached
            policy = _parse_impl(
                body, Path(source_path), digest, entities, templates_body,
                catalogue_document, patterns_document,
            )
            if len(_INJECTED_PARSE_CACHE) >= 8:
                _INJECTED_PARSE_CACHE.pop(next(iter(_INJECTED_PARSE_CACHE)))
            _INJECTED_PARSE_CACHE[key] = policy
            return policy
        return _parse_impl(
            body, Path(source_path), digest, entities, templates_body,
            catalogue_document, patterns_document,
        )


# Content-keyed cache for fully-injected parses; see `from_text`.
# Bounded: a handful of document generations in one process, oldest
# evicted first. The policy is frozen with mapping-proxy fields, so
# sharing one instance across builds cannot be mutated by a caller.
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
    catalogue_document: Mapping[str, Any],
    patterns_document: Mapping[str, Any],
) -> str:
    digest = hashlib.sha256()
    for part in (
        body,
        str(source_path),
        templates_body,
        _content_digest(entities),
        _content_digest(catalogue_document),
        _content_digest(patterns_document),
    ):
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def load_candidate_catalogue(
    policy: ResolverPolicy,
    entities: Mapping[str, Any] | None = None,
    templates_body: str | None = None,
    catalogue_document: Mapping[str, Any] | None = None,
) -> Mapping[str, Mapping[str, tuple[str, ...]]]:
    """Load and validate the referenced catalogue from one file snapshot.

    The parse, structural checks, pattern checks and returned mapping all come from the same
    string. A concurrent file edit cannot make the generator consume content that was not
    validated, and the digest is computed from the same immutable mapping.
    """
    source = config_io.resolve_repo_path(policy.candidate_catalogue.path)
    return _parse_candidate_catalogue(
        source,
        "candidate catalogue",
        policy.allowed_patterns,
        entities,
        _templates_by_session(templates_body),
        catalogue_document,
    )


def candidate_catalogue_digest(
    catalogue: Mapping[str, Mapping[str, tuple[str, ...]]],
) -> str:
    """Deterministic digest of the validated catalogue content.

    Sessions, slots and candidate order are semantically relevant: order is the blueprint
    tie-break, not incidental. The canonical JSON form therefore keeps the order but sorts the
    mapping keys.
    """
    payload = {
        str(session): {
            str(slot): [str(exercise_id) for exercise_id in ids]
            for slot, ids in sorted(slots.items())
        }
        for session, slots in sorted(catalogue.items())
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def validate_text(body: str) -> ResolverPolicy:
    """Parse an edited document without requiring it to exist on disk."""
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return _parse(body, Path("<edited>"), digest)


def _read_text(path: Path, where: str) -> str:
    """Read a UTF-8 YAML file and normalise every read failure.

    The caller needs a configuration error, not a raw FileNotFoundError or UnicodeDecodeError,
    but the original exception stays attached as the cause so the CLI/UI can still show why.
    """
    try:
        body, _source = config_io.read_text(where, path)
        return body
    except (OSError, UnicodeDecodeError) as exc:
        raise ResolverPolicyError(f"{where}: cannot read {path}: {exc}") from exc


def _load_yaml(body: str, where: str) -> Any:
    """Parse YAML with strict key rules and duplicate-key detection.

    PyYAML silently keeps the last duplicate mapping key. A policy file where a second
    max_per_pattern overrides the first would be accepted as if nothing were wrong, so walk
    the composed node tree before loading. The walk also rejects merge keys, non-string
    mapping keys and recursive aliases, while allowing ordinary anchors and shared aliases.
    """
    try:
        node = yaml.compose(body, Loader=yaml.SafeLoader)
        if node is not None:
            _check_duplicate_keys(node, where, "")
        return yaml.safe_load(body) or {}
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
    """Validate mapping keys and reject recursive aliases.

    The active set contains only the nodes on the current recursion path. A shared alias used
    in two sibling positions is therefore validated in both contexts; a node that reaches
    itself is rejected instead of recursing forever.
    """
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
    """Parse one policy document with the shipped taxonomy, cached by content digest."""
    return _parse_impl(body, source_path, digest, None, None, None)


def _parse_impl(
    body: str,
    source_path: Path,
    digest: str,
    entities: Mapping[str, Any] | None,
    templates_body: str | None = None,
    catalogue_document: Mapping[str, Any] | None = None,
    patterns_document: Mapping[str, Any] | None = None,
) -> ResolverPolicy:
    """Parse one policy document, rejecting unknown keys before they silently do nothing."""
    raw = _load_yaml(body, source_path.name)
    if not isinstance(raw, Mapping):
        raise ResolverPolicyError(f"{source_path.name}: top level must be a mapping")
    _unknown_keys(
        raw,
        {
            "schema_version",
            "candidate_catalogue",
            "required_patterns",
            "allowed_patterns",
            "allowed_families",
            "slot_pools",
            "redundancy",
            "top_set",
        },
        source_path.name,
    )

    schema_version = str(raw.get("schema_version", "unversioned"))
    if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        raise ResolverPolicyError(
            f"{source_path.name}: unsupported schema {schema_version!r}; "
            f"supported: {SUPPORTED_SCHEMA_VERSIONS}"
        )

    templates_by_session = _templates_by_session(templates_body)
    required = _required_patterns(
        raw.get("required_patterns"), source_path.name, entities
    )
    allowed = _allowed_patterns(
        raw.get("allowed_patterns"), source_path.name, entities, templates_by_session,
    )
    allowed_families = _allowed_families(
        raw.get("allowed_families"), source_path.name, entities,
        templates_by_session, patterns_document,
    )
    # Effective permitted set unions fine patterns with family patterns.
    allowed = _union_family_patterns(
        allowed, allowed_families, entities, patterns_document
    )
    candidate = _candidate_catalogue(
        raw.get("candidate_catalogue"), source_path.name, allowed, entities,
        templates_by_session, catalogue_document,
    )
    pools = _slot_pools(
        raw.get("slot_pools"), source_path.name, allowed, entities,
        templates_by_session,
    )
    redundancy = _redundancy(raw.get("redundancy"), source_path.name)
    top_set = _top_set(raw.get("top_set"), source_path.name, entities)

    return ResolverPolicy(
        schema_version=schema_version,
        candidate_catalogue=candidate,
        required_patterns=MappingProxyType(dict(required)),
        allowed_patterns=MappingProxyType(dict(allowed)),
        allowed_families=MappingProxyType(dict(allowed_families)),
        slot_pools=MappingProxyType(
            {session: MappingProxyType(dict(slots)) for session, slots in pools.items()}
        ),
        redundancy=redundancy,
        top_set=top_set,
        digest=digest,
        source_path=source_path,
    )


def _candidate_catalogue(
    value: Any,
    where: str,
    allowed: Mapping[str, tuple[str, ...]],
    entities: Mapping[str, Any] | None = None,
    templates_by_session: Mapping[str, Any] | None = None,
    catalogue_document: Mapping[str, Any] | None = None,
) -> CandidateCatalogue:
    body = _mapping(value, f"{where}: candidate_catalogue")
    _unknown_keys(body, {"mode", "path"}, f"{where}: candidate_catalogue")
    mode = str(body.get("mode", "reference"))
    if mode not in CANDIDATE_MODES:
        raise ResolverPolicyError(
            f"{where}: candidate_catalogue.mode must be one of {CANDIDATE_MODES}"
        )
    path_text = _non_empty_str(body.get("path"), f"{where}: candidate_catalogue.path")
    resolved = _check_catalogue_path(path_text, where)
    _validate_candidate_catalogue(
        resolved, where, allowed, entities, templates_by_session, catalogue_document
    )
    return CandidateCatalogue(mode=mode, path=path_text)


def _check_catalogue_path(path_text: str, where: str) -> Path:
    relative = Path(path_text)
    if relative.is_absolute() or ".." in relative.parts:
        raise ResolverPolicyError(
            f"{where}: candidate_catalogue.path must be a relative path inside the repository"
        )
    root = config_io.repo_root().resolve()
    resolved = (root / relative).resolve()
    if not resolved.is_relative_to(root):
        raise ResolverPolicyError(
            f"{where}: candidate_catalogue.path resolves outside the repository"
        )
    return resolved


def _parse_candidate_catalogue(
    source: Path,
    where: str,
    allowed: Mapping[str, tuple[str, ...]] | None = None,
    entities: Mapping[str, Any] | None = None,
    templates_by_session: Mapping[str, Any] | None = None,
    catalogue_document: Mapping[str, Any] | None = None,
) -> Mapping[str, Mapping[str, tuple[str, ...]]]:
    """Read, validate and build the catalogue from one immutable text snapshot.

    Validation and construction share the parsed mapping, so a concurrent file edit cannot
    make the generator consume content that was not checked.
    """
    label = f"{where}: candidate catalogue {source.name}"
    if catalogue_document is None:
        body = _read_text(source, label)
        raw = _load_yaml(body, label)
    else:
        raw = catalogue_document
    if not isinstance(raw, Mapping):
        raise ResolverPolicyError(f"{label}: top level must be a mapping")
    _unknown_keys(raw, {"slots"}, label)
    slots = _mapping(raw.get("slots"), f"{label}: slots")
    if set(slots) != set(SESSION_TYPES):
        raise ResolverPolicyError(
            f"{label}: slots must define exactly {SESSION_TYPES}; got {sorted(slots)}"
        )
    templates_by_session = templates_by_session or _templates_by_session()
    known_slots = _slot_ids(templates_by_session)
    slots_by_session = _slots_by_session(templates_by_session)
    entities = entities if entities is not None else exercises.taxonomy().entities
    explicit_allowed = allowed or {}
    out: dict[str, Mapping[str, tuple[str, ...]]] = {}
    for session_type, slot_map in slots.items():
        session = str(session_type)
        slot_body = _mapping(slot_map, f"{label}: slots.{session}")
        mutable: dict[str, tuple[str, ...]] = {}
        for slot_id, raw_ids in slot_body.items():
            slot = str(slot_id)
            if slot not in known_slots:
                raise ResolverPolicyError(
                    f"{label}: slots.{session} has unknown slot {slot!r}"
                )
            candidate_ids = _exercise_list(
                raw_ids, f"{label}: slots.{session}.{slot}", entities
            )
            if not candidate_ids:
                raise ResolverPolicyError(
                    f"{label}: slots.{session}.{slot} must not be empty"
                )
            # The catalogue carries extra slots that are not part of every blueprint
            # (for example an accessory pull-up entry under squat). Validate patterns only
            # where the slot is actually selectable; the extra entries stay harmless.
            if slot in slots_by_session[session]:
                permitted = _permitted_patterns(
                    session, slot, explicit_allowed, templates_by_session, entities
                )
                for exercise_id in candidate_ids:
                    pattern = entities[exercise_id].get("pattern")
                    if not pattern or str(pattern) not in permitted:
                        raise ResolverPolicyError(
                            f"{label}: slots.{session}.{slot} candidate "
                            f"{exercise_id!r} has pattern {pattern!r}; permitted "
                            f"{sorted(permitted)}"
                        )
            mutable[slot] = candidate_ids
        out[session] = MappingProxyType(mutable)
    return MappingProxyType(out)


def _validate_candidate_catalogue(
    source: Path,
    where: str,
    allowed: Mapping[str, tuple[str, ...]] | None = None,
    entities: Mapping[str, Any] | None = None,
    templates_by_session: Mapping[str, Any] | None = None,
    catalogue_document: Mapping[str, Any] | None = None,
) -> None:
    """Compatibility wrapper: validate only, discarding the parsed catalogue."""
    _parse_candidate_catalogue(
        source, where, allowed, entities, templates_by_session, catalogue_document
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
    out: dict[str, tuple[str, ...]] = {}
    for session_type in SESSION_TYPES:
        out[session_type] = _pattern_list(
            body.get(session_type), f"{where}: required_patterns.{session_type}", known
        )
    return out


def _allowed_patterns(
    value: Any,
    where: str,
    entities: Mapping[str, Any] | None = None,
    templates_by_session: Mapping[str, Any] | None = None,
) -> dict[str, tuple[str, ...]]:
    body = _mapping(value, f"{where}: allowed_patterns")
    slot_ids = _slot_ids(templates_by_session)
    known = _known_patterns(entities)
    out: dict[str, tuple[str, ...]] = {}
    for slot_id, patterns in body.items():
        slot = str(slot_id)
        if slot not in slot_ids:
            raise ResolverPolicyError(
                f"{where}: allowed_patterns has unknown slot {slot!r}"
            )
        out[slot] = _pattern_list(
            patterns, f"{where}: allowed_patterns.{slot}", known
        )
    return out


def _allowed_families(value, where, entities=None, templates_by_session=None, patterns_document=None):
    if value is None:
        return {}
    body = _mapping(value, f"{where}: allowed_families")
    slot_ids = _slot_ids(templates_by_session)
    registry = pattern_registry.registry_from_config(
        patterns_document, entities=entities
    )
    known = set(registry.families())
    out = {}
    for slot_id, families in body.items():
        slot = str(slot_id)
        if slot not in slot_ids:
            raise ResolverPolicyError(
                f"{where}: allowed_families has unknown slot {slot!r}"
            )
        if not isinstance(families, (list, tuple)) or not families:
            raise ResolverPolicyError(
                f"{where}: allowed_families.{slot} must be a non-empty list"
            )
        parsed = []
        for family in families:
            name = _non_empty_str(family, f"{where}: allowed_families.{slot}")
            if name not in known:
                raise ResolverPolicyError(
                    f"{where}: allowed_families.{slot} unknown family {name!r}"
                )
            if name in parsed:
                raise ResolverPolicyError(
                    f"{where}: allowed_families.{slot} duplicate family {name!r}"
                )
            parsed.append(name)
        out[slot] = tuple(parsed)
    return out


def _union_family_patterns(allowed, allowed_families, entities=None, patterns_document=None):
    if not allowed_families:
        return allowed
    registry = pattern_registry.registry_from_config(
        patterns_document, entities=entities
    )
    out = dict(allowed)
    for slot, families in allowed_families.items():
        patterns = list(out.get(slot, ()))
        for family in families:
            for pattern in registry.patterns_in_family(family):
                if pattern not in patterns:
                    patterns.append(pattern)
        out[slot] = tuple(patterns)
    return out


def _slot_pools(
    value: Any,
    where: str,
    allowed: Mapping[str, tuple[str, ...]],
    entities: Mapping[str, Any] | None = None,
    templates_by_session: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, tuple[str, ...]]]:
    """Parse and validate the per-session slot-pool overrides against the templates."""
    body = _mapping(value, f"{where}: slot_pools")
    templates_by_session = templates_by_session or _templates_by_session()
    slots_by_session = _slots_by_session(templates_by_session)
    entities = entities if entities is not None else exercises.taxonomy().entities
    out: dict[str, dict[str, tuple[str, ...]]] = {}
    for session_type, raw_slots in body.items():
        session = str(session_type)
        if session not in SESSION_TYPES:
            raise ResolverPolicyError(
                f"{where}: slot_pools has unknown session {session!r}"
            )
        slot_body = _mapping(raw_slots, f"{where}: slot_pools.{session}")
        out[session] = {}
        for slot_id, raw_ids in slot_body.items():
            slot = str(slot_id)
            if slot not in slots_by_session[session]:
                raise ResolverPolicyError(
                    f"{where}: slot_pools.{session} has unknown slot {slot!r}"
                )
            candidates = _exercise_list(
                raw_ids, f"{where}: slot_pools.{session}.{slot}", entities
            )
            if not candidates:
                raise ResolverPolicyError(
                    f"{where}: slot_pools.{session}.{slot} must not be empty"
                )
            permitted = _permitted_patterns(
                session, slot, allowed, templates_by_session, entities
            )
            for exercise_id in candidates:
                pattern = entities[exercise_id].get("pattern")
                if not pattern or str(pattern) not in permitted:
                    raise ResolverPolicyError(
                        f"{where}: slot_pools.{session}.{slot} candidate "
                        f"{exercise_id!r} has pattern {pattern!r}; permitted "
                        f"{sorted(permitted)}"
                    )
            out[session][slot] = candidates
    return out


def _permitted_patterns(
    session: str,
    slot_id: str,
    allowed: Mapping[str, tuple[str, ...]],
    templates_by_session: Mapping[str, templates.SessionTemplate],
    entities: Mapping[str, Any],
) -> set[str]:
    """Patterns a slot may use for a candidate pool.

    An explicit allowed_patterns entry is the configured flexibility. Otherwise the slot keeps
    the patterns of its blueprint defaults, including every exercise_variants entry.
    """
    if slot_id in allowed:
        return set(allowed[slot_id])
    for slot in templates_by_session[session].slots:
        if slot.id != slot_id:
            continue
        patterns = {
            str(entities[exercise].get("pattern"))
            for exercise in slot.exercises
            if entities.get(exercise, {}).get("pattern")
        }
        if patterns:
            return patterns
    raise ResolverPolicyError(
        f"slot_pools.{session}.{slot_id}: no blueprint patterns are available"
    )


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
    # The session's primary-main-lift check in top_set.plan_top_set still narrows it.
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


def _exercise_list(
    value: Any, where: str, entities: Mapping[str, Any]
) -> tuple[str, ...]:
    if value is None:
        value = ()
    if not isinstance(value, (list, tuple)):
        raise ResolverPolicyError(f"{where}: expected a list")
    out: list[str] = []
    for item in value:
        exercise_id = _non_empty_str(item, where)
        if exercise_id not in entities:
            raise ResolverPolicyError(f"{where}: unknown exercise {exercise_id!r}")
        if exercise_id in out:
            raise ResolverPolicyError(f"{where}: duplicate exercise {exercise_id!r}")
        out.append(exercise_id)
    return tuple(out)



def _known_patterns(entities: Mapping[str, Any] | None = None) -> set[str]:
    entities = entities if entities is not None else exercises.taxonomy().entities
    return {
        str(entity["pattern"])
        for entity in entities.values()
        if entity.get("pattern")
    }


@lru_cache(maxsize=4)
def _templates_by_session(
    templates_body: str | None = None,
) -> dict[str, Any]:
    """The four templates, parsed once from the document or loaded once from disk."""
    if templates_body is None:
        return {session: templates.SessionTemplate.load(session) for session in SESSION_TYPES}
    return {
        session: templates.SessionTemplate.from_document(session, templates_body)
        for session in SESSION_TYPES
    }


def _slot_ids(templates_by_session: Mapping[str, Any] | None = None) -> set[str]:
    templates_by_session = templates_by_session or _templates_by_session()
    out: set[str] = set()
    for session in SESSION_TYPES:
        out.update(slot.id for slot in templates_by_session[session].slots)
    return out


def _slots_by_session(
    templates_by_session: Mapping[str, Any] | None = None,
) -> dict[str, set[str]]:
    templates_by_session = templates_by_session or _templates_by_session()
    return {
        session: {slot.id for slot in templates_by_session[session].slots}
        for session in SESSION_TYPES
    }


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

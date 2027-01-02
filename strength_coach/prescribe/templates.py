"""Day templates: which slots a generated session contains.

`ingest.sessions` answers "which session type was this?"; this module answers "what should
the session contain?". A slot references a named exercise collection (the single
source of candidate membership in ``config/catalogue.v1.yaml``), carries its
session role, and keeps one optional default exercise for the fixed-template
path and display; the resolver reads collection membership and ignores the
default. The schema version is checked so a stale template fails loudly.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

from strength_coach.utils import config_io, exercise_collections, yaml_files

SUPPORTED_SCHEMA_VERSIONS = ("2.2.0",)
SLOT_ROLES = exercise_collections.COLLECTION_ROLES
LOAD_SOURCES = ("e1rm", "double_progression", "bodyweight")
SESSION_TYPES = ("squat", "hinge", "bench_squat", "bench_hinge")


class TemplateError(ValueError):
    """The day template is missing a prescription block or contradicts the constitution."""

    code = "config.template"


@dataclass(frozen=True)
class Slot:
    """One session slot: scheme, collection reference, role and default.

    ``members`` is the collection's ordered membership, resolved when the
    template is loaded with the catalogue document. A slot built by hand
    (a forced/catalogue carrier) may carry a singleton ``members`` tuple and
    no collection name. ``default_exercise`` is the fixed-template/display
    choice only; it grants no resolver permission.
    """

    id: str
    sets: int
    reps_low: int
    reps_high: int
    rir_low: int | None
    rir_high: int | None
    rest_s: int | None
    essential: bool
    load_source: str
    collection: str | None = None
    default_exercise: str | None = None
    role: str = "accessory"
    members: tuple[str, ...] = field(default_factory=tuple)
    # Power work is prescribed by intent and quality, not by a load target: it is excluded
    # from weekly rep-scheme undulation and carries no double-progression citation.
    power: bool = False
    # Optional flare policy. None/auto derives from the taxonomy and the essential flag;
    # hold_effort and erector_dose are explicit template choices (DEC-SPINE-07).
    flare: str | None = None
    # Power work is quality-limited: it carries this stop rule instead of an RIR target
    # (DEC-POWER-02).
    quality_stop: str | None = None

    @property
    def is_main(self) -> bool:
        """The session's primary slot, by role — never by default exercise."""
        return self.role == "primary"


@dataclass(frozen=True)
class SessionTemplate:
    """Validated ordered slots and provenance for one session type."""

    session_type: str
    label: str
    slots: tuple[Slot, ...]
    schema_version: str
    #: PRG-SCHED-001: a hinge day refuses direct-erector work.
    hinge_day: bool = False
    # choose_one groups: (group_id, alternative slot ids in config order).
    # Exactly one alternative is emitted; alternatives are adjacent slots.
    choose_one: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # SHA-256 of the shipped YAML body; provenance can identify the blueprint without a
    # database copy of the file.
    digest: str = ""

    @property
    def main_slot(self) -> Slot | None:
        """The primary-role slot, or None for a shaped/accessory template."""
        return next((slot for slot in self.slots if slot.is_main), None)

    @property
    def primary_exercise(self) -> str | None:
        """The main slot's default (the selected lift on a generated template).

        Read-only convenience for callers that need the chosen/default main
        lift id; main-slot *detection* is by role via :attr:`main_slot`.
        """
        main = self.main_slot
        return main.default_exercise if main is not None else None

    def group_of(self, slot_id: str) -> str | None:
        """Return the choose_one group containing `slot_id`, or None."""
        for group, alternatives in self.choose_one:
            if slot_id in alternatives:
                return group
        return None

    def pruned(self, kept_ids: set[str]) -> SessionTemplate:
        """Template restricted to kept slots; groups shrink/dissolve cleanly."""
        from dataclasses import replace as _replace

        groups = []
        for group, alternatives in self.choose_one:
            kept = tuple(item for item in alternatives if item in kept_ids)
            if len(kept) >= 2:
                groups.append((group, kept))
        return _replace(
            self,
            slots=tuple(slot for slot in self.slots if slot.id in kept_ids),
            choose_one=tuple(groups),
        )

    def rep_ranges(self) -> dict[str, tuple[int, int]]:
        """Map every exercise in the template to its slot's inclusive rep range."""
        ranges: dict[str, tuple[int, int]] = {}
        for slot in self.slots:
            for exercise_id in slot.members:
                ranges[exercise_id] = (slot.reps_low, slot.reps_high)
        return ranges

    @classmethod
    def from_document(
        cls, session_type: str, body: str, *, source_name: str | None = None,
        collections_document: Mapping[str, Any] | None = None,
        entities: Mapping[str, Any] | None = None,
        patterns_document: Mapping[str, Any] | None = None,
    ) -> SessionTemplate:
        """Build one session type from the document body already in memory.

        The core-boundary path uses this: the template document travels in the input, so the
        engine never reads a file. The body — not a parsed mapping — is the input because the
        template's provenance digest is a SHA-256 of those exact bytes, and a re-serialised
        mapping would not reproduce it. `load` delegates here.
        """
        source = source_name or "<document>"
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        template = _parse_session_template(str(session_type), source, digest, body)
        if collections_document is not None:
            template = resolve_collections(
                template,
                collections_document,
                entities=entities,
                patterns_document=patterns_document,
            )
        return template

    @classmethod
    def load(cls, session_type: str,
             path: str | Path | None = None) -> SessionTemplate:
        """Load one session type, resolving collections from the shipped catalogue."""
        from strength_coach.utils import exercises

        body, source = config_io.read_text("session_types", path)
        catalogue, _catalogue_source = config_io.load_yaml("catalogue")
        patterns, _patterns_source = config_io.load_yaml("patterns")
        return cls.from_document(
            session_type,
            body,
            source_name=str(source),
            collections_document=catalogue or {},
            entities=exercises.taxonomy().entities,
            patterns_document=patterns or {},
        )



def resolve_collections(
    template: SessionTemplate,
    collections_document: Mapping[str, Any],
    *,
    entities: Mapping[str, Any] | None = None,
    patterns_document: Mapping[str, Any] | None = None,
) -> SessionTemplate:
    """Attach collection membership to every slot, validating references.

    Collection existence, role agreement and default membership are checked
    here, so a template edit that names a missing collection or a default
    outside it fails before any prescription reads it. A missing default is
    filled with the collection's first canonical member for the fixed-template
    path and display only; the resolver still derives its candidate pool from
    collection membership.
    """
    from dataclasses import replace as _replace

    collections = exercise_collections.parse_collections(
        collections_document,
        entities=entities,
        patterns_document=patterns_document,
    )
    slots = []
    for slot in template.slots:
        if slot.collection is None:
            slots.append(slot)
            continue
        collection = collections.get(slot.collection)
        if collection is None:
            raise TemplateError(
                f"{template.session_type}/{slot.id}: unknown collection "
                f"{slot.collection!r}"
            )
        if collection.role != slot.role:
            raise TemplateError(
                f"{template.session_type}/{slot.id}: slot role {slot.role!r} does "
                f"not match collection {slot.collection!r} role {collection.role!r}"
            )
        default_exercise = slot.default_exercise
        if default_exercise is None:
            default_exercise = collection.members[0]
        if default_exercise not in collection.members:
            raise TemplateError(
                f"{template.session_type}/{slot.id}: default_exercise "
                f"{default_exercise!r} is not a member of collection "
                f"{slot.collection!r}"
            )
        slots.append(_replace(
            slot, default_exercise=default_exercise, members=collection.members,
        ))
    return _replace(template, slots=tuple(slots))


@lru_cache(maxsize=8)
def _parse_session_template(session_type: str, source_name: str, digest: str,
                            body: str) -> SessionTemplate:
    """Parse one session type's prescription block into an immutable template."""
    raw = yaml_files.load_yaml_text(body) or {}
    schema_version = str(raw.get("schema_version", "unversioned"))
    if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        raise TemplateError(
            f"unsupported session-types schema {schema_version!r}; "
            f"supported: {SUPPORTED_SCHEMA_VERSIONS}"
        )
    types = raw.get("session_types") or {}
    if session_type not in types:
        raise TemplateError(f"session type {session_type!r} is not defined in {Path(source_name).name}")
    block = types[session_type].get("prescription")
    if not block:
        raise TemplateError(f"session type {session_type!r} has no prescription block")
    hinge_day = types[session_type].get("hinge_day")
    if not isinstance(hinge_day, bool):
        raise TemplateError(
            f"{session_type}: hinge_day must be true or false (PRG-SCHED-001, issue #98)"
        )
    slots = tuple(_parse_slot(entry, f"{session_type}/{entry.get('id', '<unnamed>')}")
                  for entry in (block.get("slots") or []))
    if not slots:
        raise TemplateError(f"session type {session_type!r} has an empty prescription block")
    _check_slots(slots, session_type)
    choose_one = _parse_choose_one(block.get("choose_one"), slots, session_type)
    return SessionTemplate(
        session_type=session_type,
        label=str(types[session_type].get("label", session_type)),
        slots=slots,
        schema_version=schema_version,
        hinge_day=hinge_day,
        digest=digest,
        choose_one=choose_one,
    )


@lru_cache(maxsize=8)
def _session_type_entries(body: str) -> Mapping[str, Any]:
    """Parse one session-types document and return its validated type entries.

    The shipped body is parsed by several validation and exporter paths in one
    build. Caching by the exact body means an edit (a new body) re-parses
    immediately, while repeated reads of the same document do not. The cached
    mapping is read-only; callers must not mutate it.
    """
    raw = yaml_files.load_yaml_text(body) or {}
    schema_version = str(raw.get("schema_version", "unversioned"))
    if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        raise TemplateError(
            f"unsupported session-types schema {schema_version!r}; "
            f"supported: {SUPPORTED_SCHEMA_VERSIONS}"
        )
    types = raw.get("session_types") or {}
    if not isinstance(types, Mapping):
        raise TemplateError("session_types must be a mapping")
    missing = sorted(set(SESSION_TYPES) - set(types))
    extra = sorted(set(types) - set(SESSION_TYPES))
    if missing or extra:
        raise TemplateError(
            f"session_types must be exactly {SESSION_TYPES}; missing {missing}, extra {extra}"
        )
    _rotation_from(raw, types)
    return types


@dataclass(frozen=True)
class Rotation:
    """PRG-SCHED-001 rolling-emphasis policy, as the session-types YAML states it."""

    window_sessions: int
    #: Rotation order; ties go to the earlier family.
    families: tuple[str, ...]
    targets: Mapping[str, int]
    family_of: Mapping[str, str]
    #: For a family with several sessions: the session each one supports.
    supports: Mapping[str, str]


def _positive_int(value: Any, what: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise TemplateError(f"{what} must be a positive whole number")
    return value


def _rotation_from(raw: Mapping[str, Any], types: Mapping[str, Any]) -> Rotation:
    """Validate the rotation block against the session types (no code defaults)."""
    block = raw.get("rotation")
    if not isinstance(block, Mapping):
        raise TemplateError("rotation must state window_sessions and families")
    rows = block.get("families")
    if not isinstance(rows, list) or not rows:
        raise TemplateError("rotation.families must list at least one family")
    targets: dict[str, int] = {}
    for row in rows:
        name = str((row or {}).get("family") or "")
        if not name or name in targets:
            raise TemplateError(f"rotation.families: missing or repeated family {name!r}")
        targets[name] = _positive_int(row.get("target"), f"rotation target for {name}")
    family_of: dict[str, str] = {}
    supports: dict[str, str] = {}
    for session_type in SESSION_TYPES:
        entry = types.get(session_type) or {}
        family = str(entry.get("family") or "")
        if family not in targets:
            raise TemplateError(f"{session_type}: family must be one of {list(targets)}")
        family_of[session_type] = family
        if entry.get("supports") is not None:
            if str(entry["supports"]) not in types:
                raise TemplateError(f"{session_type}: supports must name a session type")
            supports[session_type] = str(entry["supports"])
    for family in targets:
        members = [name for name, own in family_of.items() if own == family]
        if not members:
            raise TemplateError(f"rotation family {family!r} has no session type")
        if len(members) > 1 and any(name not in supports for name in members):
            raise TemplateError(
                f"family {family!r} has several sessions, so each must state supports"
            )
    return Rotation(
        window_sessions=_positive_int(
            block.get("window_sessions"), "rotation.window_sessions"
        ),
        families=tuple(targets),
        targets=targets,
        family_of=family_of,
        supports=supports,
    )


@lru_cache(maxsize=8)
def _cached_rotation(body: str) -> Rotation:
    types = _session_type_entries(body)
    return _rotation_from(yaml_files.load_yaml_text(body) or {}, types)


def rotation_policy(body: str | None = None) -> Rotation:
    """The rotation from the supplied session-types body or the config file."""
    if body is None:
        body, _source = config_io.read_text("session_types")
    return _cached_rotation(body)


def _session_type_document(body: str | None) -> Mapping[str, Any]:
    """Return the validated type entries from the supplied body or the config file."""
    if body is None:
        body, _source = config_io.read_text("session_types")
    return _session_type_entries(body)


def hinge_day_by_session_type(body: str | None = None) -> dict[str, bool]:
    """YAML-authoritative hinge-day flags for every configured session type.

    PRG-SCHED-001 treats a hinge day as one that refuses direct-erector work.
    The flag is required for every type (fail-fast, no code default), so the
    flag-off validator and the Rust exporter read the same policy.
    """
    types = _session_type_document(body)
    flags: dict[str, bool] = {}
    for name in SESSION_TYPES:
        flag = (types.get(name) or {}).get("hinge_day")
        if not isinstance(flag, bool):
            raise TemplateError(
                f"{name}: hinge_day must be true or false (PRG-SCHED-001, issue #98)"
            )
        flags[name] = flag
    return flags


def hinge_day_for(session_type: str, body: str | None = None) -> bool:
    """Whether one session type is a hinge day, from the YAML policy.

    A host-only shape such as the synthetic `accessory` fallback is not a
    configured session type and is not a hinge day (pre-existing behaviour);
    configured types must carry the boolean flag (fail-fast above).
    """
    flags = hinge_day_by_session_type(body)
    return bool(flags.get(session_type, False))


def all_rep_ranges(
    *,
    body: str | None = None,
    collections_document: Mapping[str, Any] | None = None,
    entities: Mapping[str, Any] | None = None,
    patterns_document: Mapping[str, Any] | None = None,
) -> dict[str, tuple[int, int]]:
    """Rep range per exercise across every day.

    The rule that needs these (`PRG-DP-001`) scopes the whole accessory collection, not just
    the day being prescribed. Using the current day's ranges left it unassessable on every day
    because each template is missing at least one scoped exercise (OPEN-QUESTIONS Q16).

    `body` is the injected template document; without it the file is read.
    """
    ranges: dict[str, tuple[int, int]] = {}
    for session_type in SESSION_TYPES:
        template = (
            SessionTemplate.from_document(
                session_type,
                body,
                collections_document=collections_document,
                entities=entities,
                patterns_document=patterns_document,
            )
            if body is not None else SessionTemplate.load(session_type)
        )
        ranges.update(template.rep_ranges())
    return ranges




def validate_text(
    body: str,
    *,
    collections_document: Mapping[str, Any] | None = None,
    entities: Mapping[str, Any] | None = None,
    patterns_document: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Parse every session type from an edited document before it is written.

    When the catalogue document is supplied, collection references, role
    agreement, default membership and choose_one references are validated
    against it; the web editor always supplies it.
    """
    raw = yaml_files.load_yaml_text(body) or {}
    schema_version = str(raw.get("schema_version", "unversioned"))
    if schema_version not in SUPPORTED_SCHEMA_VERSIONS:
        raise TemplateError(
            f"unsupported session-types schema {schema_version!r}; "
            f"supported: {SUPPORTED_SCHEMA_VERSIONS}"
        )
    types = raw.get("session_types") or {}
    missing = sorted(set(SESSION_TYPES) - set(types))
    extra = sorted(set(types) - set(SESSION_TYPES))
    if missing or extra:
        raise TemplateError(f"session_types must be exactly {SESSION_TYPES}; missing {missing}, extra {extra}")
    for session_type in SESSION_TYPES:
        block = (types.get(session_type) or {}).get("prescription")
        if not block:
            raise TemplateError(f"{session_type}: missing prescription block")
        if not isinstance((types.get(session_type) or {}).get("hinge_day"), bool):
            raise TemplateError(
                f"{session_type}: hinge_day must be true or false (PRG-SCHED-001, issue #98)"
            )
        slots = block.get("slots") or []
        if not slots:
            raise TemplateError(f"{session_type}: prescription has no slots")
        if not any(bool(slot.get("essential")) for slot in slots):
            raise TemplateError(f"{session_type}: at least one slot must be essential")
        for slot in slots:
            if slot.get("exercise") or slot.get("exercise_variants"):
                raise TemplateError(
                    f"{session_type}/{slot.get('id', '<unnamed>')}: exercise/"
                    "exercise_variants are retired; use collection, "
                    "default_exercise and role"
                )
            if not slot.get("collection"):
                raise TemplateError(
                    f"{session_type}/{slot.get('id', '<unnamed>')}: collection is required"
                )
        template = _parse_session_template(
            session_type, f"<edited {session_type}>", "edited", body
        )
        if collections_document is not None:
            resolve_collections(
                template,
                collections_document,
                entities=entities,
                patterns_document=patterns_document,
            )
    _rotation_from(raw, types)
    return raw


def _parse_slot(entry: Mapping[str, Any], day: str) -> Slot:
    """Parse one slot entry, validating its load source, flare policy and rep range."""
    where = f"{day}: slot {entry.get('id', '<unnamed>')}"
    if entry.get("exercise") or entry.get("exercise_variants"):
        raise TemplateError(
            f"{where}: exercise/exercise_variants are retired; use collection, "
            "default_exercise and role"
        )
    collection = entry.get("collection")
    if not isinstance(collection, str) or not collection.strip():
        raise TemplateError(f"{where}: collection is required")
    default_exercise = entry.get("default_exercise")
    if default_exercise is not None and (
        not isinstance(default_exercise, str) or not default_exercise.strip()
    ):
        raise TemplateError(f"{where}: default_exercise must be a non-empty string")
    role = entry.get("role")
    if role not in SLOT_ROLES:
        raise TemplateError(f"{where}: role must be one of {SLOT_ROLES}")

    load_source = str(entry.get("load_source", "e1rm"))
    if load_source not in LOAD_SOURCES:
        raise TemplateError(f"{where}: load_source must be one of {LOAD_SOURCES}")

    flare = entry.get("flare")
    if flare is not None and flare not in ("auto", "hold_effort", "erector_dose"):
        raise TemplateError(
            f"{where}: flare must be auto, hold_effort or erector_dose"
        )

    reps = entry.get("reps") or {}
    power = bool(entry.get("power", False))
    quality_stop = entry.get("quality_stop")
    if power:
        if entry.get("rir") is not None:
            raise TemplateError(
                f"{where}: power work must not carry an RIR target; use quality_stop "
                "(DEC-POWER-02)"
            )
        if not isinstance(quality_stop, str) or not quality_stop.strip():
            raise TemplateError(f"{where}: power work needs a quality_stop")
        rir_low = rir_high = None
    else:
        if quality_stop is not None:
            raise TemplateError(f"{where}: quality_stop is only for power work")
        rir = entry.get("rir") or {}
        try:
            rir_low = int(rir["low"])
            rir_high = int(rir["high"])
        except KeyError as exc:
            raise TemplateError(f"{where}: missing required field {exc}") from exc
    try:
        slot = Slot(
            id=str(entry["id"]),
            sets=int(entry.get("sets", 3)),
            reps_low=int(reps["low"]),
            reps_high=int(reps["high"]),
            rir_low=rir_low,
            rir_high=rir_high,
            rest_s=int(entry["rest_s"]) if entry.get("rest_s") is not None else None,
            essential=bool(entry.get("essential", True)),
            load_source=load_source,
            collection=collection.strip(),
            default_exercise=(
                default_exercise.strip() if isinstance(default_exercise, str) else None
            ),
            role=str(role),
            power=power,
            flare=str(flare) if flare is not None else None,
            quality_stop=str(quality_stop) if power else None,
        )
    except KeyError as exc:
        raise TemplateError(f"{where}: missing required field {exc}") from exc

    if slot.reps_low > slot.reps_high:
        raise TemplateError(f"{where}: reps.low > reps.high")
    if (
        slot.rir_low is not None
        and slot.rir_high is not None
        and slot.rir_low > slot.rir_high
    ):
        raise TemplateError(f"{where}: rir.low > rir.high")
    if slot.sets <= 0:
        raise TemplateError(f"{where}: sets must be positive")
    return slot


def _check_slots(slots: tuple[Slot, ...], session_type: str) -> None:
    seen: set[str] = set()
    for slot in slots:
        if slot.id in seen:
            raise TemplateError(f"duplicate slot id {slot.id!r}")
        seen.add(slot.id)
        if (slot.role == "power") != slot.power:
            raise TemplateError(
                f"{session_type}/{slot.id}: role 'power' and power: true must agree"
            )
        if slot.role in ("primary", "support") and not slot.essential:
            raise TemplateError(
                f"{session_type}/{slot.id}: {slot.role} slots must be essential"
            )
    primaries = [slot.id for slot in slots if slot.is_main]
    if len(primaries) != 1:
        raise TemplateError(
            f"{session_type}: exactly one primary-role slot is required; got {primaries}"
        )


def _parse_choose_one(raw, slots, session_type):
    """Validate choose_one groups: unique ids, refs exist, >=2 alternatives,
    each slot in at most one group, alternatives adjacent in the slot list."""
    if raw is None:
        return ()
    if not isinstance(raw, Mapping):
        raise TemplateError(f"{session_type}: choose_one must be a mapping")
    positions = {slot.id: index for index, slot in enumerate(slots)}
    seen_slots: set[str] = set()
    groups = []
    for group_id, alternatives in raw.items():
        group = str(group_id)
        if not group.strip():
            raise TemplateError(f"{session_type}: choose_one group id must be non-empty")
        if not isinstance(alternatives, (list, tuple)) or len(alternatives) < 2:
            raise TemplateError(
                f"{session_type}: choose_one.{group} needs at least two alternatives"
            )
        ids = tuple(str(item) for item in alternatives)
        if len(set(ids)) != len(ids):
            raise TemplateError(f"{session_type}: choose_one.{group} repeats a slot")
        for slot_id in ids:
            if slot_id not in positions:
                raise TemplateError(
                    f"{session_type}: choose_one.{group} references unknown slot {slot_id!r}"
                )
            if slot_id in seen_slots:
                raise TemplateError(
                    f"{session_type}: slot {slot_id!r} belongs to more than one choose_one group"
                )
            seen_slots.add(slot_id)
        indices = [positions[slot_id] for slot_id in ids]
        if indices != list(range(min(indices), min(indices) + len(ids))):
            raise TemplateError(
                f"{session_type}: choose_one.{group} alternatives must be adjacent "
                "in the slot list, in config order"
            )
        groups.append((group, ids))
    return tuple(groups)

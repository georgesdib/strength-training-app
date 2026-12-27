"""Day templates: which slots a generated session contains.

`ingest.sessions` answers "which session type was this?"; this module answers "what should
the session contain?". The schema version is checked so a stale template fails loudly.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from strength_coach.utils import config_io

SUPPORTED_SCHEMA_VERSIONS = ("1.0.0",)
LOAD_SOURCES = ("e1rm", "double_progression", "bodyweight")
SESSION_TYPES = ("squat", "hinge", "bench_squat", "bench_hinge")
#: Session types that are hinge days for PRG-SCHED-001 (direct
#: erector work refused). One definition: the flag-off gate and
#: the Rust exporter (which stamps `session.hinge_day` as a
#: judged fact) read it here, so session-type vocabulary lives
#: in exactly one place and never in the Rust core.
HINGE_SESSION_TYPES = frozenset({"hinge", "bench_hinge"})


class TemplateError(ValueError):
    """The day template is missing a prescription block or contradicts the constitution."""

    code = "config.template"


@dataclass(frozen=True)
class Slot:
    """Exercise slot requirements and prescription targets from a session template."""

    id: str
    sets: int
    reps_low: int
    reps_high: int
    rir_low: int | None
    rir_high: int | None
    rest_s: int | None
    essential: bool
    load_source: str
    exercise: str | None = None
    variants: tuple[str, ...] = field(default_factory=tuple)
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
    def exercises(self) -> tuple[str, ...]:
        """Return the single fixed exercise or all configured variants for this slot."""
        if self.exercise:
            return (self.exercise,)
        return self.variants


@dataclass(frozen=True)
class SessionTemplate:
    """Validated ordered slots and provenance for one session type."""

    session_type: str
    label: str
    slots: tuple[Slot, ...]
    schema_version: str
    primary_exercise: str | None = None
    # choose_one groups: (group_id, alternative slot ids in config order).
    # Exactly one alternative is emitted; alternatives are adjacent slots.
    choose_one: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # SHA-256 of the shipped YAML body; provenance can identify the blueprint without a
    # database copy of the file.
    digest: str = ""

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
            for exercise_id in slot.exercises:
                ranges[exercise_id] = (slot.reps_low, slot.reps_high)
        return ranges

    @classmethod
    def from_document(
        cls, session_type: str, body: str, *, source_name: str | None = None,
    ) -> SessionTemplate:
        """Build one session type from the document body already in memory.

        The core-boundary path uses this: the template document travels in the input, so the
        engine never reads a file. The body — not a parsed mapping — is the input because the
        template's provenance digest is a SHA-256 of those exact bytes, and a re-serialised
        mapping would not reproduce it. `load` delegates here.
        """
        source = source_name or "<document>"
        digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
        return _parse_session_template(str(session_type), source, digest, body)

    @classmethod
    def load(cls, session_type: str,
             path: str | Path | None = None) -> SessionTemplate:
        """Load and validate one session type from the versioned template file."""
        body, source = config_io.read_text("session_types", path)
        return cls.from_document(session_type, body, source_name=str(source))


@lru_cache(maxsize=8)
def _parse_session_template(session_type: str, source_name: str, digest: str,
                            body: str) -> SessionTemplate:
    """Parse one session type's prescription block into an immutable template."""
    raw = yaml.safe_load(body) or {}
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
    slots = tuple(_parse_slot(entry, f"{session_type}/{entry.get('id', '<unnamed>')}")
                  for entry in (block.get("slots") or []))
    if not slots:
        raise TemplateError(f"session type {session_type!r} has an empty prescription block")
    _check_ids(slots)
    choose_one = _parse_choose_one(block.get("choose_one"), slots, session_type)
    return SessionTemplate(
        session_type=session_type,
        label=str(types[session_type].get("label", session_type)),
        slots=slots,
        schema_version=schema_version,
        primary_exercise=(
            str(types[session_type].get("primary_exercise"))
            if types[session_type].get("primary_exercise")
            else next((s.exercise for s in slots if s.essential and s.exercise), None)
        ),
        digest=digest,
        choose_one=choose_one,
    )


def all_rep_ranges(*, body: str | None = None) -> dict[str, tuple[int, int]]:
    """Rep range per exercise across every day.

    The rule that needs these (`PRG-DP-001`) scopes the whole accessory collection, not just
    the day being prescribed. Using the current day's ranges left it unassessable on every day
    because each template is missing at least one scoped exercise (OPEN-QUESTIONS Q16).

    `body` is the injected template document; without it the file is read.
    """
    ranges: dict[str, tuple[int, int]] = {}
    for session_type in SESSION_TYPES:
        template = (
            SessionTemplate.from_document(session_type, body)
            if body is not None else SessionTemplate.load(session_type)
        )
        ranges.update(template.rep_ranges())
    return ranges




def validate_text(body: str) -> dict[str, Any]:
    """Parse every session type from an edited document before it is written."""
    raw = yaml.safe_load(body) or {}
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
        slots = block.get("slots") or []
        if not slots:
            raise TemplateError(f"{session_type}: prescription has no slots")
        if not any(bool(slot.get("essential")) for slot in slots):
            raise TemplateError(f"{session_type}: at least one slot must be essential")
        for slot in slots:
            has_exercise = bool(slot.get("exercise"))
            has_variants = bool(slot.get("exercise_variants"))
            if has_exercise == has_variants:
                raise TemplateError(
                    f"{session_type}/{slot.get('id', '<unnamed>')}: use exactly one of "
                    "exercise or exercise_variants"
                )
        _parse_session_template(session_type, f"<edited {session_type}>", "edited", body)
    return raw


def _parse_slot(entry: Mapping[str, Any], day: str) -> Slot:
    """Parse one slot entry, validating its load source, flare policy and rep range."""
    where = f"{day}: slot {entry.get('id', '<unnamed>')}"
    exercise = entry.get("exercise")
    variants = tuple(str(v) for v in (entry.get("exercise_variants") or ()))
    if not exercise and not variants:
        raise TemplateError(f"{where}: needs exercise or exercise_variants")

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
            exercise=str(exercise) if exercise else None,
            variants=variants,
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


def _check_ids(slots: tuple[Slot, ...]) -> None:
    seen: set[str] = set()
    for slot in slots:
        if slot.id in seen:
            raise TemplateError(f"duplicate slot id {slot.id!r}")
        seen.add(slot.id)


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

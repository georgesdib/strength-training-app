"""Minimum effective session: a volume-only, user-selected fallback.

This is not a fatigue model and never changes load, RIR or exercise identity. It removes
non-essential accessory work first; the deeper tier reduces main-lift sets to a floor. It is
applied after the automatic modifiers, so it can only take work away.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from strength_coach.prescribe import templates
from strength_coach.prescribe.models import PrescriptionItem
from strength_coach.utils import config_io, exercises

MODIFIER = "MOD-MIN-001"
ACCESSORY_SESSION_TYPE = "accessory"


@dataclass(frozen=True)
class MinimumSessionConfig:
    """Requirements for retaining a safe minimum session after reductions."""

    targets_minutes: tuple[int, ...]
    default_target_minutes: int
    accessory_floor_sets: int
    main_lift_floor_sets: int
    set_seconds: int
    warmup_set_seconds: int
    pattern_history_days: int
    accessory_max_sets: int

    @classmethod
    def from_document(cls, raw: Mapping[str, Any] | None) -> MinimumSessionConfig:
        """Build from an already-parsed document.

        The core-boundary path uses this: the document is part of the input, so the engine never
        reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        raw = raw or {}
        # YAML is authoritative (issue #96 PR C): every key must be
        # present in minimum-session.v1.yaml. The same document feeds
        # the flag-off minimum/time-fit reducers, the flag-on
        # exporter's session-fit facts and the finalisation estimate,
        # so no path keeps a code default or a silent clamp that
        # would mask a missing or invalid value.
        for key in (
            "targets_minutes", "default_target_minutes", "accessory_floor_sets",
            "main_lift_floor_sets", "set_seconds", "warmup_set_seconds",
            "pattern_history_days", "accessory_max_sets",
        ):
            if key not in raw or raw[key] is None:
                raise ValueError(f"minimum-session config missing required key: {key}")
        targets = tuple(int(value) for value in raw["targets_minutes"])
        default = int(raw["default_target_minutes"])
        if not targets or any(value <= 0 for value in targets):
            raise ValueError("minimum-session targets must be positive")
        if default not in targets:
            raise ValueError("default_target_minutes must be one of targets_minutes")
        values = {
            key: int(raw[key])
            for key in (
                "accessory_floor_sets", "main_lift_floor_sets", "set_seconds",
                "warmup_set_seconds", "pattern_history_days", "accessory_max_sets",
            )
        }
        for key, value in values.items():
            if value < 1:
                raise ValueError(f"minimum-session {key} must be at least 1")
        return cls(
            targets_minutes=targets,
            default_target_minutes=default,
            **values,
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> MinimumSessionConfig:
        raw, _source = config_io.load_yaml("minimum_session", path)
        return cls.from_document(raw)


def allowed_targets(config: MinimumSessionConfig | None = None) -> tuple[int, ...]:
    """The targets the builder accepts, shared by every request boundary.

    The web and iOS handlers validate against this list, so a client cannot ask for a target
    the builder will reject after the plan request has already been accepted.
    """
    return (config if config is not None else MinimumSessionConfig.load()).targets_minutes


def targets_text(config: MinimumSessionConfig | None = None) -> str:
    """Human-readable allowed targets for validation errors, e.g. "30, 45 or 60"."""
    values = [str(value) for value in allowed_targets(config)]
    if len(values) == 1:
        return values[0]
    return ", ".join(values[:-1]) + " or " + values[-1]


def fallback_target_minutes(
    config: MinimumSessionConfig | None = None,
    *,
    requested: int | None = None,
    required_minutes: int | None = None,
) -> int:
    """Effective accessory-fallback fill target.

    A rescue is the minimum viable session: use an explicit minimum
    request when present, else the smallest YAML minimum-session
    target, and never fill past the athlete's profile maximum
    (`required_minutes`). Every fallback entry point shares this rule
    so the CLI, web, iOS and engine paths record the same target.
    """
    cfg = config if config is not None else MinimumSessionConfig.load()
    target = int(requested) if requested is not None else min(cfg.targets_minutes)
    if required_minutes is not None:
        target = min(target, int(required_minutes))
    return target


def _field(item: Any, name: str, default: Any = None) -> Any:
    """Read a plan item as a PrescriptionItem or as its persisted dict form."""
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def estimate_minutes(items: Iterable[Any],
                     config: MinimumSessionConfig | None = None) -> float:
    """Planning estimate from sets, rests and warm-up sets. Not a measured duration.

    Items may be `PrescriptionItem`s or the dict form stored in a workout plan, so the
    ended-workout view recomputes the same estimate the build used instead of trusting a
    number the athlete may have edited away (`LIM-47`).
    """
    cfg = config if config is not None else MinimumSessionConfig.load()
    total = 0.0
    for item in items:
        rest = float(_field(item, "rest_s") or 0)
        total += int(_field(item, "sets") or 0) * (cfg.set_seconds + rest)
        total += len(_field(item, "warmup") or ()) * cfg.warmup_set_seconds
    return round(total / 60.0, 1)


@dataclass(frozen=True)
class ResolverMinimumShape:
    """A pre-assignment session shape for the resolver."""

    template: templates.SessionTemplate
    note: dict[str, Any]
    retained_patterns: tuple[str, ...]

@dataclass(frozen=True)
class AccessoryRequest:
    """A normalised explicit accessory-only request."""

    session_type: str
    minimum_session: bool
    minimum_accessories_only: bool
    minimum_include_main: bool
    minimum_target_minutes: int | None


ACCESSORY_TOP_SET_WARNING = (
    "Top set not applied: accessory-only minimum session has no main lift"
)


def normalise_accessory_request(
    *,
    session_type: str,
    minimum_session: bool,
    minimum_accessories_only: bool,
    minimum_include_main: bool,
    minimum_target_minutes: int | None,
    default_target_minutes: int,
) -> AccessoryRequest:
    """Normalise an explicit accessory-only request for every resolver entry point.

    Selecting the accessory session type and selecting accessories-only on a
    normal type are the same request: the synthetic accessory identity, a minimum
    session with no main tier, and a positive fill target (the stated target, else
    the caller's default). Non-accessory requests are returned unchanged.
    """
    if session_type != ACCESSORY_SESSION_TYPE and not minimum_accessories_only:
        return AccessoryRequest(
            session_type=session_type,
            minimum_session=minimum_session,
            minimum_accessories_only=minimum_accessories_only,
            minimum_include_main=minimum_include_main,
            minimum_target_minutes=minimum_target_minutes,
        )
    return AccessoryRequest(
        session_type=ACCESSORY_SESSION_TYPE,
        minimum_session=True,
        minimum_accessories_only=True,
        minimum_include_main=False,
        minimum_target_minutes=(
            int(minimum_target_minutes)
            if minimum_target_minutes is not None
            else int(default_target_minutes)
        ),
    )


def explicit_accessory_target(*, requested: int | None, required_minutes: int) -> int:
    """The explicit accessory-only fill target: stated target, else the profile maximum."""
    return int(requested) if requested is not None else int(required_minutes)


def accessory_shape_from_core(
    *,
    template: templates.SessionTemplate,
    slot_patterns: Mapping[str, str],
    outcome: Mapping[str, Any],
) -> ResolverMinimumShape:
    """The shape provenance the core reported (flag-on), as the note reads it."""
    retained = [str(slot_id) for slot_id in outcome["retained_slot_ids"]]
    omitted = [str(slot_id) for slot_id in outcome["omitted_slot_ids"]]
    defaults = {slot.id: slot.default_exercise for slot in template.slots}
    patterns = tuple(sorted({slot_patterns[slot_id] for slot_id in retained}))
    return ResolverMinimumShape(
        template=template,
        note={
            "requested": True,
            "applied": True,
            "target_minutes": int(outcome["target_minutes"]),
            "include_main": False,
            "accessories_only": True,
            "before_minutes": float(outcome["before_minutes"]),
            # The fallback when the core's minimum stage cannot run.
            "after_minutes": float(outcome["after_minutes"]),
            "added_sets": int(outcome["added_sets"]),
            "removed_sets": int(outcome["removed_sets"]),
            "removed_exercises": [defaults[i] for i in omitted if defaults.get(i)],
            "retained_slots": retained,
            "omitted_slots": omitted,
            "retained_patterns": list(patterns),
            "omitted_patterns": [slot_patterns[i] for i in omitted],
            "omitted_required_patterns": [],
        },
        retained_patterns=patterns,
    )


def resolver_shape_note(
    shape: ResolverMinimumShape,
    *,
    after_minutes: float | None,
    unavailable_reason: str | None = None,
) -> dict[str, Any]:
    """Complete a shaped minimum-session note with the final outcome.

    `after_minutes` is the final estimate (flag-off) or the core minimum outcome
    (flag-on); `None` falls back to the shape's own estimate. A core outcome that
    could not apply because the prescription is not executable sets
    `unavailable_reason`.
    """
    note = dict(shape.note)
    target = int(note["target_minutes"])
    before = float(note["before_minutes"])
    if after_minutes is None:
        raw_after = note.get("after_minutes")
        after_minutes = float(raw_after) if raw_after is not None else None
    note["after_minutes"] = after_minutes
    if unavailable_reason is not None:
        note["applied"] = False
        note["status"] = "unavailable"
        note["reason"] = unavailable_reason
        return note
    note["status"] = (
        "applied" if after_minutes is not None and after_minutes <= target else "partial"
    )
    note["reason"] = (
        f"estimated {before:.1f} -> {after_minutes or 0.0:.1f} min; "
        f"target {target} min"
        if note["status"] == "applied"
        else f"floors reached at {after_minutes or 0.0:.1f} min; target {target} min"
    )
    return note


def slot_pattern(slot: templates.Slot, taxonomy: Mapping[str, Mapping[str, Any]]) -> str:
    ordered = ((slot.default_exercise,) if slot.default_exercise else ()) + slot.members
    for exercise_id in ordered:
        pattern = (taxonomy.get(exercise_id) or {}).get("pattern")
        if pattern:
            return str(pattern)
    return "unclassified"


def _least_trained(
    store, end: str, slots: list[templates.Slot], taxonomy: Mapping[str, Mapping[str, Any]],
    *, window_days: int,
) -> list[templates.Slot]:
    start = (dt.date.fromisoformat(end) - dt.timedelta(days=window_days)).isoformat()
    frame = store.clean_sets(start=start, end=end)
    latest: dict[str, str] = {}
    if not frame.empty:
        for row in frame.itertuples(index=False):
            entity = taxonomy.get(str(row.exercise_id)) or {}
            pattern = entity.get("pattern")
            if not pattern:
                continue
            key = str(pattern)
            day = str(row.date)[:10]
            if day > latest.get(key, ""):
                latest[key] = day
    return sorted(
        slots,
        key=lambda slot: (
            slot.power,
            latest.get(slot_pattern(slot, taxonomy), ""),
            slots.index(slot),
        ),
    )


def build_accessory_template(
    *,
    body: str | None = None,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
    collections_document: Mapping[str, Any] | None = None,
    patterns_document: Mapping[str, Any] | None = None,
) -> templates.SessionTemplate:
    """A synthetic cross-template pool for an accessory-only session.

    No main-lift slots are present. Duplicate exercises are removed across templates so the
    same movement cannot appear twice; power slots are retained and ranked last by the shape.

    `body` is the injected session-types document; `entities` the injected taxonomy. Without
    them the file and the process singleton are read, which keeps the adapter and the shape
    tooling working unchanged.
    """
    documents = {
        session_type: (
            templates.SessionTemplate.from_document(
                session_type, body,
                collections_document=collections_document,
                entities=entities,
                patterns_document=patterns_document,
            )
            if body is not None
            else templates.SessionTemplate.load(session_type)
        )
        for session_type in templates.SESSION_TYPES
    }
    slots: list[templates.Slot] = []
    seen: set[tuple[str, ...]] = set()
    seen_patterns: set[str] = set()
    taxonomy = entities if entities is not None else exercises.taxonomy().entities
    # Patterns another accessory slot already represents by its default:
    # a widened collection member of such a pattern (face pull in the
    # row collection, leg extension in split squat) must not also enter
    # this slot's truncated pool, or the slot survives shaping on a
    # candidate with no load history and the fallback becomes
    # infeasible instead of omitting the slot (issue #113 stage 2).
    default_patterns = {
        str((taxonomy.get(slot.default_exercise or "") or {}).get("pattern"))
        for source in documents.values()
        for slot in source.slots
        if not slot.essential and slot.default_exercise
    }
    for session_type, source in documents.items():
        for slot in source.slots:
            if slot.essential:
                continue
            key = (slot.collection,) if slot.collection else tuple(sorted(slot.members))
            pattern = slot_pattern(slot, taxonomy)
            if key in seen or (not slot.power and pattern in seen_patterns):
                continue
            seen.add(key)
            if not slot.power:
                seen_patterns.add(pattern)
            # The synthetic slot carries its default plus up to two members
            # of a different pattern. Before collections, catalogue additions
            # were keyed by the original session/slot id, so an acc_* slot's
            # effective pool was its template exercise/variants (at most
            # three, default first, sometimes spanning patterns such as
            # knee-flexion/nordic); widening it to the whole collection makes
            # the beam prune every feasible finalist when most members have
            # no load history.
            default = slot.default_exercise or slot.members[0]
            default_pattern = (taxonomy.get(default) or {}).get("pattern")
            members = (default, *(
                member for member in slot.members
                if member != default
                and (taxonomy.get(member) or {}).get("pattern") != default_pattern
                and (taxonomy.get(member) or {}).get("pattern") not in default_patterns
            ))[:3]
            slots.append(replace(
                slot, id=f"acc_{session_type}_{slot.id}", members=members,
            ))
    if not slots:
        raise ValueError("accessory session has no eligible slots")
    digest = "accessory:" + ":".join(
        template.digest for template in documents.values()
    )
    return templates.SessionTemplate(
        session_type=ACCESSORY_SESSION_TYPE,
        label="Accessory only",
        slots=tuple(slots),
        schema_version="2.0.0",
        digest=digest,
    )


def build_resolver_shape(
    store,
    *,
    for_date: str,
    session_type: str,
    target_minutes: int,
    include_main: bool,
    accessories_only: bool,
) -> ResolverMinimumShape:
    """Choose the session's slots before the resolver sees them.

    The resolver then assigns exercises only inside this frozen shape. This is what prevents
    the post-selection deletion that used to make minimum-session plans infeasible.

    The view carries the configuration documents, so the shape is built from them and never
    from `config/`.
    """
    cfg = MinimumSessionConfig.from_document(store.config.minimum_session)
    entities = store.taxonomy.entities if store.taxonomy is not None else None
    is_accessory = session_type == ACCESSORY_SESSION_TYPE
    if is_accessory:
        if target_minutes <= 0:
            raise ValueError("target_minutes must be positive")
        accessories_only = True
    elif target_minutes not in cfg.targets_minutes:
        raise ValueError(f"target_minutes must be one of {cfg.targets_minutes}")
    template = (
        build_accessory_template(
            body=store.config.session_types, entities=entities,
            collections_document=store.config.collections,
            patterns_document=store.config.patterns,
        )
        if is_accessory
        else templates.SessionTemplate.from_document(
            session_type, store.config.session_types,
            collections_document=store.config.collections,
            entities=entities,
            patterns_document=store.config.patterns,
        )
    )
    taxonomy = entities if entities is not None else exercises.taxonomy().entities
    essential = [slot for slot in template.slots if slot.essential]
    optional = (
        list(template.slots) if is_accessory else [
            slot for slot in template.slots
            if not slot.essential and not slot.power
        ]
    )
    ranked_optional = _least_trained(
        store, for_date, optional, taxonomy, window_days=cfg.pattern_history_days,
    )
    base = [] if accessories_only else essential
    selection_base = base
    if include_main and not accessories_only:
        selection_base = [
            replace(slot, sets=min(int(slot.sets), cfg.main_lift_floor_sets))
            if slot.essential else slot
            for slot in base
        ]
    chosen_optional = []
    chosen_groups: set[str] = set()
    for slot in ranked_optional:
        group = template.group_of(slot.id)
        if group is not None and group in chosen_groups:
            continue
        trial = selection_base + chosen_optional + [slot]
        if estimate_minutes(trial, cfg) <= target_minutes:
            chosen_optional.append(slot)
            if group is not None:
                chosen_groups.add(group)
    chosen = base + chosen_optional
    chosen_ids = {slot.id for slot in chosen}
    ordered = [slot for slot in template.slots if slot.id in chosen_ids]
    resized = []
    for slot in ordered:
        if slot.essential and not accessories_only and include_main:
            sets = min(int(slot.sets), cfg.main_lift_floor_sets)
        elif not slot.essential:
            # Minimum shaping is not a reason to throw away accessory sets when the selected
            # pattern still fits the target; use the planned set count up to the configured cap.
            sets = min(int(slot.sets), cfg.accessory_max_sets)
        else:
            sets = int(slot.sets)
        resized.append(replace(slot, sets=sets))
    if not resized:
        raise ValueError("minimum session shape has no slots")
    added_sets = 0
    if is_accessory:
        # Fill the target with additional sets after patterns are chosen. The final engine
        # pass enforces the same cap after volume modifiers and the injury ceiling, so later trims
        # still win.
        by_id = {slot.id: slot for slot in resized}
        while True:
            best_id = None
            best_minutes = -1.0
            for slot in chosen_optional:
                current = by_id[slot.id]
                if int(current.sets) >= cfg.accessory_max_sets:
                    continue
                trial = list(resized)
                index = next(i for i, existing in enumerate(trial) if existing.id == slot.id)
                trial[index] = replace(current, sets=int(current.sets) + 1)
                minutes = estimate_minutes(trial, cfg)
                if minutes <= target_minutes and minutes > best_minutes:
                    best_id = slot.id
                    best_minutes = minutes
            if best_id is None:
                break
            index = next(i for i, existing in enumerate(resized) if existing.id == best_id)
            resized[index] = replace(
                resized[index], sets=int(resized[index].sets) + 1,
            )
            by_id[best_id] = resized[index]
            added_sets += 1
    removed_slots = [slot.id for slot in template.slots if slot.id not in chosen_ids]
    retained_patterns = tuple(
        dict.fromkeys(slot_pattern(slot, taxonomy) for slot in resized)
    )
    before = estimate_minutes(template.slots, cfg)
    after = estimate_minutes(resized, cfg)
    removed_sets = sum(int(slot.sets) for slot in template.slots) - sum(
        int(slot.sets) for slot in resized
    )
    status = "applied" if after <= target_minutes else "partial"
    reason = (
        f"estimated {before:.1f} -> {after:.1f} min; target {target_minutes} min"
        if status == "applied"
        else f"floors reached at {after:.1f} min; target {target_minutes} min"
    )
    note = {
        "requested": True,
        "applied": True,
        "status": status,
        "reason": reason,
        "target_minutes": target_minutes,
        "include_main": include_main,
        "accessories_only": accessories_only,
        "before_minutes": before,
        "after_minutes": after,
        "added_sets": added_sets,
        "removed_sets": max(0, removed_sets),
        "removed_exercises": [
            slot.default_exercise
            for slot in template.slots
            if slot.id in removed_slots and slot.default_exercise
        ],
        "retained_slots": [slot.id for slot in resized],
        "omitted_slots": removed_slots,
        "retained_patterns": list(retained_patterns),
        "omitted_patterns": [
            slot_pattern(slot, taxonomy)
            for slot in template.slots if slot.id in removed_slots
        ],
    }
    if is_accessory:
        note["retained_patterns"] = sorted(retained_patterns)
        note["omitted_required_patterns"] = []
    return ResolverMinimumShape(
        template=replace(template.pruned(chosen_ids), slots=tuple(resized)),
        note=note,
        retained_patterns=retained_patterns,
    )


def _available(items: list[PrescriptionItem]) -> tuple[bool, str | None]:
    for item in items:
        if item.load_kg is None or item.unknown_load_reason:
            return False, f"{item.exercise_id} has no executable load"
    return True, None


def _change(item: PrescriptionItem, sets: int) -> PrescriptionItem:
    return replace(
        item,
        sets=int(sets),
        rationale_refs=tuple(item.rationale_refs) + (MODIFIER,),
    )


def apply(items: Iterable[PrescriptionItem], *, target_minutes: int,
          include_main: bool = False,
          config: MinimumSessionConfig | None = None) -> dict[str, Any]:
    """Return items and a provenance note. Never adds work or changes load/RIR."""
    cfg = config if config is not None else MinimumSessionConfig.load()
    if target_minutes not in cfg.targets_minutes:
        raise ValueError(f"target_minutes must be one of {cfg.targets_minutes}")
    current = list(items)
    before = estimate_minutes(current, cfg)
    available, reason = _available(current)
    if not available:
        return {
            "requested": True, "applied": False, "status": "unavailable",
            "reason": reason, "target_minutes": target_minutes,
            "include_main": include_main, "before_minutes": before,
            "after_minutes": before, "removed_sets": 0, "removed_exercises": [],
            "items": tuple(current),
        }
    if before <= target_minutes:
        return {
            "requested": True, "applied": False, "status": "already_short",
            "reason": f"estimated {before:g} min is already within {target_minutes} min",
            "target_minutes": target_minutes, "include_main": include_main,
            "before_minutes": before, "after_minutes": before,
            "removed_sets": 0, "removed_exercises": [],
        }

    after = list(current)
    removed_sets = 0
    removed_exercises: list[str] = []
    # Exercise by exercise, not round-robin (owner decision,
    # 2026-12-30): trim sets from the last non-essential exercise
    # one at a time — to zero, when the exercise is gone — then
    # repeat with the next, stopping as soon as the target is met
    # (which may leave the exercise being trimmed with fewer sets).
    # A minimum session therefore keeps its earlier exercises at
    # their planned dose instead of thinning every exercise to the
    # floor. The accessory floor only bounds the last remaining
    # item: a minimum session is never trimmed to empty.
    for index in range(len(after) - 1, -1, -1):
        item = after[index]
        if item.essential:
            continue
        sets = int(item.sets)
        while sets > 0 and estimate_minutes(after, cfg) > target_minutes:
            if len(after) <= 1 and sets <= cfg.accessory_floor_sets:
                break
            sets -= 1
            removed_sets += 1
            if sets == 0:
                removed_exercises.append(item.exercise_id)
                del after[index]
            else:
                # _change appends the modifier ref; apply it once.
                after[index] = (
                    _change(item, sets)
                    if MODIFIER not in after[index].rationale_refs
                    else replace(after[index], sets=sets)
                )
        if estimate_minutes(after, cfg) <= target_minutes:
            break

    if include_main and estimate_minutes(after, cfg) > target_minutes:
        for index in range(len(after) - 1, -1, -1):
            item = after[index]
            if not item.essential:
                continue
            if item.sets > cfg.main_lift_floor_sets:
                removed_sets += item.sets - cfg.main_lift_floor_sets
                after[index] = _change(item, cfg.main_lift_floor_sets)
                if estimate_minutes(after, cfg) <= target_minutes:
                    break

    final = estimate_minutes(after, cfg)
    if final > target_minutes:
        status = "partial"
        note_reason = (
            f"floors reached at an estimated {final:g} min; target {target_minutes} min"
        )
    else:
        status = "applied"
        note_reason = (
            f"estimated {before:g} -> {final:g} min; target {target_minutes} min"
        )
    return {
        "requested": True,
        "applied": bool(removed_sets or removed_exercises),
        "status": status,
        "reason": note_reason,
        "target_minutes": target_minutes,
        "include_main": include_main,
        "before_minutes": before,
        "after_minutes": final,
        "removed_sets": removed_sets,
        "removed_exercises": removed_exercises,
        "items": tuple(after),
    }

"""Read and edit the exercise catalogue without rewriting the commented taxonomy.

The UI writes a small override file (`config/exercises/overrides.v1.yaml`); `Taxonomy.load`
merges it over the checked-in base. Ids are immutable because changing one would orphan the
history that was just canonicalised under it.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from strength_coach.utils import exercises, paths

ID_RE = re.compile(r"^[a-z][a-z0-9_]*$")
VBT_FAMILY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_SKIP = {"id"}


def _read(path: Path) -> dict:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _override_doc() -> dict:
    raw = _read(paths.exercise_overrides_yaml())
    raw.setdefault("schema_version", "1.0.0")
    raw.setdefault("entities", {})
    return raw


def _as_list(value: Any, field: str) -> list:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    if isinstance(value, str):
        return [part.strip() for part in value.replace(",", "\n").splitlines() if part.strip()]
    raise ValueError(f"{field} must be a list")


def _normalise(entity_id: str, props: Mapping[str, Any], current: Mapping[str, Any]) -> dict:
    if not ID_RE.match(entity_id):
        raise ValueError("id must be lower_snake_case, start with a letter, and contain only a-z, 0-9, _")
    if not isinstance(props, Mapping):
        raise ValueError("properties must be an object")

    merged = dict(current)
    for key, value in props.items():
        if key in _SKIP:
            if str(value) != entity_id:
                raise ValueError("an exercise id cannot be changed")
            continue
        merged[str(key)] = value
    # Day roles are derived from the templates; never store an editable copy.
    merged.pop("day_roles", None)

    display = str(merged.get("display") or "").strip()
    if not display:
        raise ValueError("display is required")
    merged["display"] = display

    log_names = []
    for name in _as_list(merged.get("log_names"), "log_names"):
        text = str(name)
        if text and text not in log_names:
            log_names.append(text)
    if not log_names:
        raise ValueError("at least one log name is required")
    merged["log_names"] = log_names

    pattern = str(merged.get("pattern") or "").strip()
    if not pattern:
        raise ValueError("pattern is required")
    # A new pattern is a taxonomy change, not a free-text value. Editing an existing row
    # whose legacy pattern is no longer in the catalogue must still be able to keep it.
    current_pattern = str(current.get("pattern") or "").strip()
    known_patterns = set(exercises.canonical_patterns())
    if pattern not in known_patterns and pattern != current_pattern:
        raise ValueError(
            "pattern must be a canonical taxonomy pattern: "
            + ", ".join(sorted(known_patterns))
        )
    merged["pattern"] = pattern

    muscles = [str(m).strip() for m in _as_list(merged.get("primary_muscles"), "primary_muscles")]
    current_muscles = {str(m).strip() for m in (current.get("primary_muscles") or [])}
    known_muscles = set(exercises.canonical_muscles())
    unknown_muscles = sorted({
        m for m in muscles if m and m not in known_muscles and m not in current_muscles
    })
    if unknown_muscles:
        raise ValueError(
            "primary_muscles contains unknown value(s): "
            + ", ".join(unknown_muscles)
            + "; known: " + ", ".join(sorted(known_muscles))
        )
    merged["primary_muscles"] = [m for m in muscles if m]

    # Explicit null/blank means "clear this optional property". A field that is simply absent
    # from the patch preserves the current value.
    for key in ("vbt_family", "spinal_cost"):
        if merged.get(key) in (None, ""):
            merged.pop(key, None)

    # VBT family is extensible by design: a genuinely new movement may need a new family.
    # The UI offers the existing families but an explicit new-family path is allowed. A new
    # family must be a stable lower_snake_case key; an existing legacy value is preserved.
    if "vbt_family" in merged:
        family = str(merged["vbt_family"]).strip()
        current_family = str(current.get("vbt_family") or "").strip()
        if family != current_family and not VBT_FAMILY_RE.match(family):
            raise ValueError(
                "vbt_family must be lower_snake_case and start with a letter"
            )
        merged["vbt_family"] = family

    # Spinal cost is an ordinal design assumption on a 0-5 scale (DEC-SPINE-06), not a
    # measurement. Half steps are deliberate (DEC-SPINE-01).
    if "spinal_cost" in merged:
        try:
            cost = float(merged["spinal_cost"])
        except (TypeError, ValueError) as exc:
            raise ValueError("spinal_cost must be a number between 0 and 5") from exc
        current_raw = current.get("spinal_cost")
        try:
            current_cost = float(current_raw) if current_raw is not None else None
        except (TypeError, ValueError):
            current_cost = None
        if cost != current_cost:
            if not 0 <= cost <= 5:
                raise ValueError("spinal_cost must be between 0 and 5")
            if abs(cost * 2 - round(cost * 2)) > 1e-9:
                raise ValueError("spinal_cost must be in 0.5 steps")
        merged["spinal_cost"] = cost

    for key in (
        "primary_compound", "loadable", "bodyweight_type", "time_based",
        "e1rm_applicable", "main_lift", "high_fatigue_spinal", "erector_family",
        "direct_erector", "counts_toward_back_extension_dose",
        "substitutable_for_back_extension",
    ):
        if key in merged and not isinstance(merged[key], bool):
            merged[key] = str(merged[key]).lower() in {"1", "true", "yes", "on"}

    return merged


def _collision(entity_id: str, log_names: list[str], merged_entities: Mapping[str, Any]) -> str | None:
    wanted = {str(n) for n in log_names}
    for other_id, entity in merged_entities.items():
        if str(other_id) == entity_id:
            continue
        for name in entity.get("log_names") or []:
            if str(name) in wanted:
                return f"log name {name!r} already belongs to {other_id}"
    return None



SESSION_ORDER = ("squat", "hinge", "bench_squat", "bench_hinge")


def _derived_day_roles() -> dict[str, list[str]]:
    """Session types where the templates actually place each exercise or variant."""
    path = paths.config_dir("templates/session-types.v1.yaml")
    if not path.exists():
        return {}
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out: dict[str, set[str]] = {}
    for session_type, body in (raw.get("session_types") or {}).items():
        for slot in ((body or {}).get("prescription") or {}).get("slots") or []:
            ids = []
            if slot.get("exercise"):
                ids.append(str(slot["exercise"]))
            ids.extend(str(x) for x in slot.get("exercise_variants") or [])
            for exercise_id in ids:
                out.setdefault(exercise_id, set()).add(str(session_type))
    return {
        exercise_id: [s for s in SESSION_ORDER if s in sessions]
        for exercise_id, sessions in out.items()
    }


def catalog() -> dict[str, Any]:
    """Every entity, its source (base/override) and the full property mapping."""
    base = _read(paths.taxonomy_yaml()).get("entities") or {}
    overrides = _override_doc().get("entities") or {}
    entities: dict[str, dict] = {}
    sources: dict[str, str] = {}
    for entity_id, entity in base.items():
        entities[str(entity_id)] = dict(entity)
        sources[str(entity_id)] = "base"
    for entity_id, patch in overrides.items():
        merged = dict(entities.get(str(entity_id), {}))
        merged.update(dict(patch or {}))
        entities[str(entity_id)] = merged
        sources[str(entity_id)] = "override" if str(entity_id) in base else "new"
    derived_roles = _derived_day_roles()
    rows = []
    for entity_id in sorted(entities):
        entity = entities[entity_id]
        entity["day_roles"] = derived_roles.get(entity_id, [])
        rows.append({
            "id": entity_id,
            "display": str(entity.get("display") or entity_id),
            "pattern": entity.get("pattern"),
            "source": sources[entity_id],
            "props": entity,
        })
    return {
        "patterns": sorted({str(e.get("pattern")) for e in entities.values() if e.get("pattern")}),
        "vbt_families": sorted({
            str(e.get("vbt_family")) for e in entities.values() if e.get("vbt_family")
        }),
        "muscles": sorted({
            str(muscle)
            for e in entities.values()
            for muscle in (e.get("primary_muscles") or [])
            if str(muscle).strip()
        }),
        "entities": rows,
    }


def save(entity_id: str, props: Mapping[str, Any]) -> dict[str, Any]:
    """Create/update one entity in the override file. Ids are immutable."""
    entity_id = str(entity_id).strip()
    base = _read(paths.taxonomy_yaml()).get("entities") or {}
    doc = _override_doc()
    overrides = doc.setdefault("entities", {})

    current = dict(base.get(entity_id, {}))
    current.update(dict(overrides.get(entity_id, {})))
    merged = _normalise(entity_id, props, current)

    check_entities = {str(k): dict(v) for k, v in base.items()}
    for other_id, patch in overrides.items():
        target = dict(check_entities.get(str(other_id), {}))
        target.update(dict(patch or {}))
        check_entities[str(other_id)] = target
    collision = _collision(entity_id, merged["log_names"], check_entities)
    if collision:
        raise ValueError(collision)

    overrides[entity_id] = merged
    path = paths.exercise_overrides_yaml()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        "# Exercise catalogue overrides written by the local UI (Exercises tab).\n"
        "# `log_names` are exact strings; ids are immutable.\n\n"
        + yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    )
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    exercises.reload_taxonomy()
    return catalog()

"""Read and edit the exercise catalogue directly, preserving the taxonomy comments.

The UI edits the checked-in `config/exercises/taxonomy.v1.yaml`; an override file is no longer
the write target. The editor is field-level: a changed scalar replaces its line, an added field
is appended, and comments around untouched fields stay where they are. Ids are immutable
because changing one would orphan the history that was just canonicalised under it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import yaml

from strength_coach.utils import (
    config_write,
    exercise_collections,
    exercises,
    paths,
    pattern_registry,
    yaml_files,
)

# Ids are slug keys, not Python identifiers. A leading digit is fine (`1_arm_row` is a real
# exercise); the only restriction is that the key is lower-case ASCII with digits/underscores.
ID_RE = re.compile(r"^[a-z0-9][a-z0-9_]*$")
VBT_FAMILY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_SKIP = {"id"}
_ENTITY_KEY = re.compile(r"^  ([a-z0-9][a-z0-9_]*):\s*(?:#.*)?$")
_FIELD_KEY = re.compile(r"^    ([A-Za-z_][A-Za-z0-9_]*):")
_TOP_LEVEL = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*:")
_FIELD_ORDER = (
    "display", "log_names", "pattern", "session_roles", "main_lift", "primary_compound",
    "primary_muscles", "e1rm_applicable", "bodyweight_type", "direct_erector",
    "programme_slot_of", "erector_family", "high_fatigue_spinal", "spinal_cost",
    "vbt_family", "loadable", "time_based", "rep_semantics",
)
# Every property an entity may carry. Derived from the taxonomy itself plus the fields
# consumers read; a genuinely new property is a schema change, so it is added here
# deliberately rather than arriving as a typo through the UI's additional-properties box.
# Keys already present on an entity are always preserved (legacy rows stay editable).
_KNOWN_FIELDS = frozenset(_FIELD_ORDER) | {
    "counts_toward_back_extension_dose", "substitutable_for_back_extension",
    "default_rir_target", "progressive_dose", "history_equivalent_of",
    "applies_to_history_only",
}
_BOOLEAN_FIELDS = (
    "primary_compound", "loadable", "bodyweight_type", "time_based",
    "e1rm_applicable", "main_lift", "high_fatigue_spinal", "erector_family",
    "direct_erector", "counts_toward_back_extension_dose",
    "substitutable_for_back_extension", "progressive_dose",
    "applies_to_history_only",
)


def _read(path: Path) -> dict:
    if not path.exists():
        return {}
    return yaml_files.load_yaml_file(path) or {}


def _yaml_field_lines(key: str, value: Any) -> list[str]:
    """Render one entity property in the inline style the taxonomy mostly uses."""
    text = yaml.safe_dump(
        value, default_flow_style=True, allow_unicode=True,
    ).strip()
    if text.endswith("\n..."):
        text = text[:-4]
    if "\n" not in text:
        return [f"    {key}: {text}"]
    dumped = yaml.safe_dump(
        {key: value}, sort_keys=False, allow_unicode=True,
    ).rstrip()
    return ["    " + line if line.strip() else "" for line in dumped.splitlines()]


def _field_keys(merged: Mapping[str, Any]) -> list[str]:
    """Stable field order for a newly appended entity or property."""
    ordered = [key for key in _FIELD_ORDER if key in merged]
    return ordered + sorted(key for key in merged if key not in _FIELD_ORDER)


def _entities_bounds(lines: list[str]) -> tuple[int, int]:
    start = next(
        (index for index, line in enumerate(lines) if line.strip() == "entities:"),
        None,
    )
    if start is None:
        raise ValueError("taxonomy has no entities section")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line and not line.startswith(" ") and _TOP_LEVEL.match(line):
            end = index
            break
    return start, end


def _entity_bounds(lines: list[str], entity_id: str) -> tuple[int, int] | None:
    start, section_end = _entities_bounds(lines)
    for index in range(start + 1, section_end):
        match = _ENTITY_KEY.match(lines[index])
        if match and match.group(1) == entity_id:
            end = index + 1
            while end < section_end:
                line = lines[end]
                if _ENTITY_KEY.match(line):
                    break
                if line and not line.startswith(" ") and _TOP_LEVEL.match(line):
                    break
                end += 1
            while end > index + 1 and (
                not lines[end - 1].strip() or not lines[end - 1].startswith(" ")
            ):
                end -= 1
            return index, end
    return None


def _field_span(lines: list[str], index: int, content_end: int) -> int:
    end = index + 1
    while end < content_end:
        line = lines[end]
        if not line.strip():
            break
        indent = len(line) - len(line.lstrip(" "))
        if indent <= 4:
            break
        end += 1
    return end


def _replace_entity(text: str, entity_id: str, merged: Mapping[str, Any],
                    base_entity: Mapping[str, Any]) -> str:
    """Field-level replacement inside one entity block; untouched comments survive."""
    lines = text.splitlines()
    bounds = _entity_bounds(lines, entity_id)
    if bounds is None:
        raise ValueError(f"unknown exercise id {entity_id!r}")
    start, content_end = bounds
    fields: dict[str, tuple[int, int]] = {}
    index = start + 1
    while index < content_end:
        match = _FIELD_KEY.match(lines[index])
        if match:
            end = _field_span(lines, index, content_end)
            fields[match.group(1)] = (index, end)
            index = end
        else:
            index += 1

    replacements: dict[int, list[str]] = {}
    removed: set[int] = set()
    for key, (begin, end) in fields.items():
        if key not in merged:
            removed.add(begin)
            for offset in range(begin + 1, end):
                removed.add(offset)
        elif base_entity.get(key) != merged[key]:
            replacements[begin] = _yaml_field_lines(key, merged[key])
            for offset in range(begin + 1, end):
                removed.add(offset)

    missing = [key for key in _field_keys(merged) if key not in fields]
    new_content: list[str] = []
    index = start + 1
    while index < content_end:
        if index in replacements:
            new_content.extend(replacements[index])
        elif index not in removed:
            new_content.append(lines[index])
        index += 1
    for key in missing:
        new_content.extend(_yaml_field_lines(key, merged[key]))
    updated = lines[: start + 1] + new_content + lines[content_end:]
    return "\n".join(updated) + "\n"


def _append_entity(text: str, entity_id: str, merged: Mapping[str, Any]) -> str:
    """Append a new entity block at the end of the entities mapping."""
    lines = text.splitlines()
    start, section_end = _entities_bounds(lines)
    insert_at = section_end
    while insert_at > start + 1 and (
        not lines[insert_at - 1].strip() or lines[insert_at - 1].startswith("#")
    ):
        insert_at -= 1
    block = [f"  {entity_id}:"]
    for key in _field_keys(merged):
        block.extend(_yaml_field_lines(key, merged[key]))
    updated = lines[:insert_at] + [""] + block + [""] + lines[insert_at:]
    return "\n".join(updated) + "\n"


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
        raise ValueError(
            "id must use lowercase letters, digits and underscores, "
            "and start with a letter or digit"
        )
    if not isinstance(props, Mapping):
        raise ValueError("properties must be an object")

    unknown = sorted(
        str(key) for key in props
        if str(key) not in _KNOWN_FIELDS and str(key) not in _SKIP
        and str(key) != "day_roles" and str(key) not in current
    )
    if unknown:
        raise ValueError(
            "unknown exercise propert" + ("y: " if len(unknown) == 1 else "ies: ")
            + ", ".join(unknown)
            + "; known properties: " + ", ".join(sorted(_KNOWN_FIELDS))
        )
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

    # Session roles plus pattern determine collection membership. They are
    # distinct from main_lift (tracked reference) and primary_compound
    # (heavy compound classification); an exercise may hold several.
    if "session_roles" in merged:
        roles = [str(role).strip() for role in _as_list(merged.get("session_roles"), "session_roles")]
        unknown_roles = sorted({role for role in roles if role not in exercise_collections.SESSION_ROLES})
        if unknown_roles:
            raise ValueError(
                "session_roles may only contain primary/support/accessory/power: "
                + ", ".join(unknown_roles)
            )
        ordered_roles = [role for role in exercise_collections.SESSION_ROLES if role in roles]
        if ordered_roles:
            merged["session_roles"] = ordered_roles
        else:
            merged.pop("session_roles", None)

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

    # Booleans are strict: the UI checkboxes and CLI JSON both send real booleans, so
    # anything else ("flase", "nope", 2) is a mistake to surface, not coerce to False.
    # Only supplied values are checked; a legacy stored value is preserved as-is.
    for key in _BOOLEAN_FIELDS:
        if key in props and not isinstance(props[key], bool):
            raise ValueError(f"{key} must be true or false")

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
    """Session types whose slots reference a collection containing the exercise."""
    path = paths.config_dir("templates/session-types.v1.yaml")
    catalogue_path = paths.config_dir("catalogue.v1.yaml")
    if not path.exists() or not catalogue_path.exists():
        return {}
    raw = yaml_files.load_yaml_file(path) or {}
    catalogue = yaml_files.load_yaml_file(catalogue_path) or {}
    try:
        collections = exercise_collections.parse_collections(catalogue)
    except (exercise_collections.CollectionError, pattern_registry.PatternRegistryError):
        # Day roles are a best-effort catalogue projection: if the catalogue's
        # pattern/role policy does not agree with the taxonomy in view, the
        # catalogue still loads; only the derived role labels are unavailable.
        return {}
    out: dict[str, set[str]] = {}
    for session_type, body in (raw.get("session_types") or {}).items():
        for slot in ((body or {}).get("prescription") or {}).get("slots") or []:
            collection = collections.get(str(slot.get("collection") or ""))
            ids = list(collection.members) if collection is not None else []
            if slot.get("default_exercise"):
                ids.append(str(slot["default_exercise"]))
            for exercise_id in ids:
                out.setdefault(exercise_id, set()).add(str(session_type))
    return {
        exercise_id: [s for s in SESSION_ORDER if s in sessions]
        for exercise_id, sessions in out.items()
    }


def catalog() -> dict[str, Any]:
    """Every entity, its source and the full property mapping."""
    base = _read(paths.taxonomy_yaml()).get("entities") or {}
    entities = {str(entity_id): dict(entity) for entity_id, entity in base.items()}
    derived_roles = _derived_day_roles()
    rows = []
    for entity_id in sorted(entities):
        entity = entities[entity_id]
        entity["day_roles"] = derived_roles.get(entity_id, [])
        rows.append({
            "id": entity_id,
            "display": str(entity.get("display") or entity_id),
            "pattern": entity.get("pattern"),
            "source": "base",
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
    """Create or update one entity in the commented taxonomy. Ids are immutable."""
    return _save(entity_id, props)


def _save(
    entity_id: str, props: Mapping[str, Any], written_text: list[str] | None = None,
) -> dict[str, Any]:
    """`save`, optionally reporting the exact taxonomy text written.

    `exercise_add` passes `written_text` so its rollback can tell the file it wrote
    apart from a concurrent edit: the text is recorded before the atomic replace, so
    it is known even if a step after the replace (reload, catalogue read) fails, and
    a replace that never happened leaves a text the file does not contain.
    """
    with config_write.CONFIG_WRITE_LOCK:
        return _save_locked(entity_id, props, written_text)


def _save_locked(
    entity_id: str, props: Mapping[str, Any], written_text: list[str] | None,
) -> dict[str, Any]:
    entity_id = str(entity_id).strip()
    path = paths.taxonomy_yaml()
    base_doc = _read(path)
    base = base_doc.get("entities") or {}
    current = dict(base.get(entity_id, {}))
    merged = _normalise(entity_id, props, current)

    collision = _collision(entity_id, merged["log_names"], base)
    if collision:
        raise ValueError(collision)

    text = path.read_text(encoding="utf-8")
    if _entity_bounds(text.splitlines(), entity_id) is None:
        text = _append_entity(text, entity_id, merged)
    else:
        text = _replace_entity(text, entity_id, merged, current)
    try:
        parsed = yaml_files.load_yaml_text(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"the taxonomy edit would not be valid YAML: {exc}") from exc
    parsed_entity = (parsed.get("entities") or {}).get(entity_id) \
        if isinstance(parsed, Mapping) else None
    if parsed_entity != merged:
        raise ValueError(
            "the taxonomy edit did not produce the expected entity: "
            f"intended {merged!r}, parsed {parsed_entity!r}"
        )
    if written_text is not None:
        written_text.append(text)
    config_write.atomic_write_text(path, text)
    exercises.reload_taxonomy()
    return catalog()

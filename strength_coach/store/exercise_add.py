"""Add one exercise across the taxonomy and the selection-catalogue source.

This is the deterministic path behind `strength-coach exercise add` and the Exercises-tab
add dialog. It writes the taxonomy with the existing comment-preserving editor, updates
`config/catalogue.v1.yaml` only for the explicitly supplied judgmental fields (tax ordinals,
candidate-pool membership and position, load-basis group, inference lists), and can refresh
the generated catalogue files. It never invents a tax ordinal, pool position or pool name.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from strength_coach.store import exercise_admin
from strength_coach.utils import config_write, exercises, paths

TAX_AXES = ("axial", "systemic", "skill", "rom")
_UNSET = object()
_TOP_LEVEL = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*:")
_SECTION_ENTITY = re.compile(r"^  ([a-z0-9][a-z0-9_]*):\s*(?:#.*)?$")
_EXCEPTION_ENTITY = re.compile(r"^  ([a-z0-9][a-z0-9_]*):\s")
_LIST_ITEM = re.compile(r"^(\s*)-(\s+)(\S.*)$")


def _catalogue_path() -> Path:
    return paths.config_dir("catalogue.v1.yaml")


def _read_document() -> dict[str, Any]:
    path = _catalogue_path()
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def choices() -> dict[str, Any]:
    """The pool, load-basis and inference names the add form may choose from."""
    doc = _read_document()
    pools = doc.get("pools") or {}
    slots = doc.get("slots") or {}
    usage: dict[str, list[str]] = {}
    for session_type, slot_map in slots.items():
        for slot, pool in (slot_map or {}).items():
            usage.setdefault(str(pool), []).append(f"{session_type}/{slot}")
    return {
        "pools": sorted(str(name) for name in pools),
        "pool_usage": {name: sorted(values) for name, values in usage.items()},
        "load_basis": sorted(str(name) for name in (doc.get("load_basis") or {})),
        "inference": sorted(
            str(name) for name, values in (doc.get("inference") or {}).items()
            if isinstance(values, list)
        ),
        "tax_axes": list(TAX_AXES),
    }


def catalogue_rows() -> dict[str, dict[str, Any]]:
    """Current catalogue values keyed by exercise id, for the edit dialog."""
    doc = _read_document()
    rows: dict[str, dict[str, Any]] = {}
    for exercise_id, tax in (doc.get("tax") or {}).items():
        rows.setdefault(str(exercise_id), {})["tax"] = {
            axis: tax.get(axis) for axis in TAX_AXES if isinstance(tax, dict)
        }
    for pool, ids in (doc.get("pools") or {}).items():
        for position, exercise_id in enumerate(ids or (), start=1):
            rows.setdefault(str(exercise_id), {}).setdefault("pools", []).append({
                "pool": str(pool), "position": position,
            })
    for group, ids in (doc.get("load_basis") or {}).items():
        for exercise_id in ids or ():
            rows.setdefault(str(exercise_id), {})["load_basis"] = str(group)
    for name, ids in (doc.get("inference") or {}).items():
        if isinstance(ids, list):
            for exercise_id in ids:
                rows.setdefault(str(exercise_id), {}).setdefault("inference", []).append(str(name))
    return rows


def _section_bounds(lines: list[str], section: str) -> tuple[int, int]:
    start = next(
        (index for index, line in enumerate(lines) if line.strip() == f"{section}:"),
        None,
    )
    if start is None:
        raise ValueError(f"catalogue source has no {section!r} section")
    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line and not line.startswith(" ") and _TOP_LEVEL.match(line):
            end = index
            break
    return start, end


def _insert_list_item(
    text: str, section: str, group: str, item: str, position: int | None,
) -> str:
    """Insert an item into a top-level section's list group, preserving the rest."""
    lines = text.splitlines()
    start, end = _section_bounds(lines, section)
    group_re = re.compile(rf"^  {re.escape(group)}:\s*(?:\[\])?\s*(?:#.*)?$")
    header = next(
        (index for index in range(start + 1, end) if group_re.match(lines[index])),
        None,
    )
    if header is None:
        raise ValueError(f"unknown {section} entry {group!r}")
    if "[]" in lines[header]:
        comment = ""
        if " #" in lines[header]:
            comment = lines[header][lines[header].index(" #"):]
        lines[header] = f"  {group}:{comment}"
    items: list[tuple[int, str, str]] = []
    index = header + 1
    while index < end:
        match = _LIST_ITEM.match(lines[index])
        if match:
            items.append((
                index, match.group(1) + "-" + match.group(2), match.group(3).strip(),
            ))
        elif lines[index].strip() and not lines[index].lstrip().startswith("#"):
            break
        index += 1
    if any(value == item for _index, _prefix, value in items):
        raise ValueError(f"{item!r} is already in {section}.{group}")
    if position is not None:
        if isinstance(position, bool) or not isinstance(position, int):
            raise ValueError("pool position must be an integer or null")
        if not 1 <= position <= len(items) + 1:
            raise ValueError(
                f"position must be between 1 and {len(items) + 1} for pool {group!r}"
            )
    if position is None or position == len(items) + 1:
        insert_at = items[-1][0] + 1 if items else header + 1
    else:
        insert_at = items[position - 1][0]
    prefix = items[0][1] if items else "  - "
    lines.insert(insert_at, f"{prefix}{item}")
    return "\n".join(lines) + "\n"


def _insert_tax(text: str, entity_id: str, tax: Mapping[str, int]) -> str:
    lines = text.splitlines()
    start, end = _section_bounds(lines, "tax")
    entities: list[tuple[int, str]] = []
    index = start + 1
    while index < end:
        match = _SECTION_ENTITY.match(lines[index])
        if match:
            entities.append((index, match.group(1)))
        index += 1
    if any(value == entity_id for _index, value in entities):
        raise ValueError(f"{entity_id!r} already has a tax entry")
    later = next((at for at, value in entities if value > entity_id), None)
    block = [f"  {entity_id}:"] + [
        f"    {axis}: {tax[axis]}" for axis in TAX_AXES
    ]
    if later is not None:
        lines = lines[:later] + block + lines[later:]
    else:
        insert_at = end
        while insert_at > start + 1 and (
            not lines[insert_at - 1].strip() or lines[insert_at - 1].startswith("#")
        ):
            insert_at -= 1
        lines = lines[:insert_at] + block + [""] + lines[insert_at:]
    return "\n".join(lines) + "\n"


def _replace_tax_entry(text: str, entity_id: str, tax: Mapping[str, int] | None) -> str:
    """Replace or remove one tax entry, leaving the surrounding entries alone."""
    lines = text.splitlines()
    start, end = _section_bounds(lines, "tax")
    found = next(
        (index for index in range(start + 1, end)
         if (match := _SECTION_ENTITY.match(lines[index]))
         and match.group(1) == entity_id),
        None,
    )
    if found is None:
        if tax is None:
            return text
        return _insert_tax(text, entity_id, tax)
    stop = found + 1
    while stop < end and not _SECTION_ENTITY.match(lines[stop]):
        stop += 1
    block = [] if tax is None else [f"  {entity_id}:"] + [
        f"    {axis}: {tax[axis]}" for axis in TAX_AXES
    ]
    updated = lines[:found] + block + lines[stop:]
    return "\n".join(updated) + "\n"


def _remove_from_section_lists(text: str, section: str, item: str) -> tuple[str, bool]:
    """Remove one item from every list group of a top-level section."""
    lines = text.splitlines()
    start, end = _section_bounds(lines, section)
    kept: list[str] = []
    removed = False
    for index, line in enumerate(lines):
        match = _LIST_ITEM.match(line) if start < index < end else None
        if match and match.group(3).strip() == item:
            removed = True
            continue
        kept.append(line)
    if removed:
        start, end = _section_bounds(kept, section)
        group_re = re.compile(r"^  ([A-Za-z0-9_]+):\s*(\[\])?\s*(#.*)?$")
        for index in range(start + 1, end):
            group = group_re.match(kept[index])
            if not group or group.group(2):
                continue
            has_items = False
            cursor = index + 1
            while cursor < end and not group_re.match(kept[cursor]):
                if _LIST_ITEM.match(kept[cursor]):
                    has_items = True
                    break
                cursor += 1
            if not has_items:
                comment = " " + group.group(3) if group.group(3) else ""
                kept[index] = f"  {group.group(1)}: []{comment}"
    return "\n".join(kept) + "\n", removed


def _remove_exception(text: str, section: str, item: str) -> tuple[str, bool]:
    """Remove one keyed exception line while preserving the file's comments."""
    lines = text.splitlines()
    start = next(
        (index for index, line in enumerate(lines) if line.strip() == f"{section}:"),
        None,
    )
    if start is None:
        return text, False
    end = len(lines)
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line and not line.startswith(" ") and _TOP_LEVEL.match(line):
            end = index
            break
    kept: list[str] = []
    removed = False
    for index, line in enumerate(lines):
        match = _EXCEPTION_ENTITY.match(line) if start < index < end else None
        if match and match.group(1) == item:
            removed = True
            continue
        kept.append(line)
    return "\n".join(kept) + "\n", removed


def _validate_tax(tax: Mapping[str, Any]) -> dict[str, int]:
    if not isinstance(tax, Mapping):
        raise ValueError("tax must be an object with axial/systemic/skill/rom")
    unknown = sorted(set(map(str, tax)) - set(TAX_AXES))
    missing = sorted(set(TAX_AXES) - set(map(str, tax)))
    if unknown or missing:
        details = []
        if missing:
            details.append("missing " + ", ".join(missing))
        if unknown:
            details.append("unknown " + ", ".join(unknown))
        raise ValueError("tax must have all four axes (axial, systemic, skill, rom): " + "; ".join(details))
    out: dict[str, int] = {}
    for axis in TAX_AXES:
        value = tax[axis]
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 3:
            raise ValueError(f"tax.{axis} must be an integer from 1 to 3")
        out[axis] = value
    return out


def _refresh_outputs() -> list[str]:
    """Regenerate the catalogue-derived files and return any remaining semantic problems."""
    root = paths.repo_root()
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from tools import build_catalogue
    from tools import catalogue as catalogue_tool

    build_catalogue.write()
    return list(catalogue_tool.problems())


def _restore_if_unchanged(
    path: Path, before: str, written: str | None, label: str, notes: list[str],
) -> None:
    """Roll one file back to `before`, but only over the exact text this add wrote.

    If the file no longer holds what this operation wrote, someone else edited it
    during the add (another process; in-process writers hold the config-write lock),
    and restoring the pre-add snapshot would erase that edit. Leave it standing and
    say so on the raised error instead.
    """
    if written is None:
        return
    try:
        current: str | None = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        current = None
    except OSError as exc:
        notes.append(f"rollback could not read {label} ({path}) to restore it: {exc}")
        return
    if current == written:
        if current != before:
            try:
                config_write.atomic_write_text(path, before)
            except Exception as exc:
                notes.append(f"rollback could not restore {label} ({path}): {exc}")
    elif current != before:
        notes.append(
            f"rollback left {label} ({path}) as it now stands: it changed during "
            "the add, so restoring the pre-add snapshot would erase that edit"
        )


def add(
    entity_id: str,
    props: Mapping[str, Any],
    *,
    tax: Mapping[str, Any] | None = None,
    pools: Mapping[str, int | None] | None = None,
    load_basis: str | None = None,
    inference: Sequence[str] = (),
    regenerate: bool = False,
) -> dict[str, Any]:
    """Create a new exercise and its explicitly supplied selection-catalogue entries.

    `pools` maps a candidate-pool name to a 1-based insert position (or None to append).
    `tax` is required when a pool is supplied because that makes the id reachable and the
    catalogue check requires the four ordinals. Tax values, pool names/positions, load-basis
    names and inference keys are validated before either file is written.

    The whole validate-snapshot-write-regenerate sequence (and any rollback) runs under
    the shared config-write lock, so a concurrent exercise/template edit or generated-doc
    refresh in this process cannot interleave with it.
    """
    with config_write.CONFIG_WRITE_LOCK:
        return _add_locked(
            entity_id, props, tax=tax, pools=pools, load_basis=load_basis,
            inference=inference, regenerate=regenerate,
        )


def _add_locked(
    entity_id: str,
    props: Mapping[str, Any],
    *,
    tax: Mapping[str, Any] | None,
    pools: Mapping[str, int | None] | None,
    load_basis: str | None,
    inference: Sequence[str],
    regenerate: bool,
) -> dict[str, Any]:
    entity_id = str(entity_id).strip()
    if not exercise_admin.ID_RE.match(entity_id):
        raise ValueError("id must be lower snake case and start with a letter or digit")
    if entity_id in exercises.taxonomy().entities:
        raise ValueError(f"exercise id {entity_id!r} already exists")
    placements = dict(pools or {})
    tax_values = _validate_tax(tax) if tax is not None else None
    if placements and tax_values is None:
        raise ValueError("tax ordinals are required when adding to a candidate pool")
    doc = _read_document()
    if load_basis is not None and load_basis not in (doc.get("load_basis") or {}):
        raise ValueError(
            "unknown load_basis " + repr(load_basis) + "; known: "
            + ", ".join(sorted(str(k) for k in (doc.get("load_basis") or {})))
        )
    if load_basis is not None and any(
        entity_id in values for values in (doc.get("load_basis") or {}).values()
    ):
        raise ValueError(f"{entity_id!r} is already in a load_basis group")
    for name in inference:
        values = (doc.get("inference") or {}).get(name)
        if values is None:
            raise ValueError(f"unknown inference key {name!r}")
        if not isinstance(values, list):
            raise ValueError(f"inference.{name} is not a list")
        if entity_id in values:
            raise ValueError(f"{entity_id!r} is already in inference.{name}")
    for pool, position in placements.items():
        if pool not in (doc.get("pools") or {}):
            known = ", ".join(sorted(str(key) for key in (doc.get("pools") or {})))
            raise ValueError(f"unknown candidate pool {pool!r}; known: {known}")
        if position is not None and (
            isinstance(position, bool) or not isinstance(position, int)
        ):
            raise ValueError("pool position must be an integer or null")

    catalogue_path = _catalogue_path()
    catalogue_before = catalogue_path.read_text(encoding="utf-8") if catalogue_path.exists() else ""
    taxonomy_path = paths.taxonomy_yaml()
    taxonomy_before = taxonomy_path.read_text(encoding="utf-8")
    text = catalogue_before
    if tax_values is not None:
        text = _insert_tax(text, entity_id, tax_values)
    for pool, position in placements.items():
        text = _insert_list_item(text, "pools", pool, entity_id, position)
    if load_basis is not None:
        text = _insert_list_item(text, "load_basis", load_basis, entity_id, None)
    for name in inference:
        text = _insert_list_item(text, "inference", name, entity_id, None)
    if text != catalogue_before:
        try:
            yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"the catalogue edit would not be valid YAML: {exc}") from exc

    catalogue_changed = text != catalogue_before
    taxonomy_written: list[str] = []
    catalogue_written: str | None = None
    refresh_attempted = False
    try:
        result = exercise_admin._save(entity_id, props, taxonomy_written)
        if catalogue_changed:
            config_write.atomic_write_text(catalogue_path, text)
            catalogue_written = text
        if regenerate:
            refresh_attempted = True
            problems = _refresh_outputs()
            if problems:
                raise ValueError("catalogue check failed after add:\n  " + "\n  ".join(problems))
    except Exception as exc:
        notes: list[str] = []
        _restore_if_unchanged(
            taxonomy_path, taxonomy_before,
            taxonomy_written[-1] if taxonomy_written else None, "the taxonomy", notes,
        )
        _restore_if_unchanged(
            catalogue_path, catalogue_before, catalogue_written,
            "the catalogue source", notes,
        )
        if refresh_attempted:
            # The failed refresh may already have rewritten generated files from the
            # added exercise; regenerate from the restored sources so they agree again.
            # A failure here is surfaced as a note, never suppressed: the generated
            # files may then be stale until the next refresh.
            try:
                problems = _refresh_outputs()
            except Exception as refresh_exc:
                notes.append(
                    "regenerating the catalogue outputs after rollback failed, so the "
                    f"generated files may be inconsistent: {refresh_exc}"
                )
            else:
                if problems:
                    notes.append(
                        "the catalogue check still fails after rollback, so the generated "
                        "files may be inconsistent:\n  " + "\n  ".join(problems)
                    )
        try:
            exercises.reload_taxonomy()
        except Exception as reload_exc:
            notes.append(f"reloading the taxonomy after rollback failed: {reload_exc}")
        for note in notes:
            exc.add_note(note)
        raise
    if catalogue_changed:
        exercises.reload_taxonomy()
    return result


def update(
    entity_id: str,
    props: Mapping[str, Any],
    *,
    tax: Any = _UNSET,
    pools: Any = _UNSET,
    load_basis: Any = _UNSET,
    regenerate: bool = False,
) -> dict[str, Any]:
    """Edit one existing exercise and any explicitly changed catalogue fields.

    Omitted keyword arguments leave the catalogue untouched. `tax=None`/`tax={}` removes the
    tax entry; `pools` with `None` or `{}` removes pool membership (otherwise it is the complete
    desired membership mapping); `load_basis=None` removes the load-basis group. Adding a
    complete tax entry also removes that id's stale `missing_tax` exception, which would
    otherwise make the catalogue check reject the edit.
    """
    with config_write.CONFIG_WRITE_LOCK:
        return _update_locked(
            entity_id, props, tax=tax, pools=pools, load_basis=load_basis,
            regenerate=regenerate,
        )


def _update_locked(
    entity_id: str,
    props: Mapping[str, Any],
    *,
    tax: Any,
    pools: Any,
    load_basis: Any,
    regenerate: bool,
) -> dict[str, Any]:
    entity_id = str(entity_id).strip()
    if entity_id not in exercises.taxonomy().entities:
        raise ValueError(f"unknown exercise id {entity_id!r}")
    doc = _read_document()
    tax_values: Any = _UNSET
    if tax is not _UNSET:
        if tax is None or (isinstance(tax, Mapping) and not tax):
            tax_values = None
        elif isinstance(tax, Mapping):
            tax_values = _validate_tax(tax)
        else:
            raise ValueError("tax must be an object with axial/systemic/skill/rom")
    placements: Any = _UNSET
    if pools is not _UNSET:
        if pools is None:
            placements = {}
        elif isinstance(pools, Mapping):
            placements = {}
            for pool, position in pools.items():
                if pool not in (doc.get("pools") or {}):
                    known = ", ".join(sorted(str(key) for key in (doc.get("pools") or {})))
                    raise ValueError(f"unknown candidate pool {pool!r}; known: {known}")
                if position is not None and (
                    isinstance(position, bool) or not isinstance(position, int)
                ):
                    raise ValueError("pool position must be an integer or null")
                placements[str(pool)] = position
        else:
            raise ValueError("pools must be an object")
    load_group: Any = _UNSET
    if load_basis is not _UNSET:
        if not load_basis:
            load_group = None
        elif load_basis not in (doc.get("load_basis") or {}):
            known = ", ".join(sorted(str(key) for key in (doc.get("load_basis") or {})))
            raise ValueError(f"unknown load_basis {load_basis!r}; known: {known}")
        else:
            load_group = str(load_basis)

    catalogue_path = _catalogue_path()
    catalogue_before = catalogue_path.read_text(encoding="utf-8") if catalogue_path.exists() else ""
    exceptions_path = paths.config_dir("catalogue-exceptions.yaml")
    exceptions_before = (
        exceptions_path.read_text(encoding="utf-8") if exceptions_path.exists() else ""
    )
    taxonomy_path = paths.taxonomy_yaml()
    taxonomy_before = taxonomy_path.read_text(encoding="utf-8")
    text = catalogue_before
    if tax_values is not _UNSET:
        text = _replace_tax_entry(text, entity_id, tax_values)
    if placements is not _UNSET:
        text, _ = _remove_from_section_lists(text, "pools", entity_id)
        for pool, position in placements.items():
            text = _insert_list_item(text, "pools", pool, entity_id, position)
    if load_group is not _UNSET:
        text, _ = _remove_from_section_lists(text, "load_basis", entity_id)
        if load_group is not None:
            text = _insert_list_item(text, "load_basis", load_group, entity_id, None)
    if text != catalogue_before:
        try:
            yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"the catalogue edit would not be valid YAML: {exc}") from exc

    exceptions_text = exceptions_before
    if tax_values not in (_UNSET, None):
        exceptions_text, _ = _remove_exception(exceptions_text, "missing_tax", entity_id)

    catalogue_changed = text != catalogue_before
    exceptions_changed = exceptions_text != exceptions_before
    taxonomy_written: list[str] = []
    catalogue_written: str | None = None
    exceptions_written: str | None = None
    refresh_attempted = False
    try:
        result = exercise_admin._save(entity_id, props, taxonomy_written)
        if catalogue_changed:
            config_write.atomic_write_text(catalogue_path, text)
            catalogue_written = text
        if exceptions_changed:
            config_write.atomic_write_text(exceptions_path, exceptions_text)
            exceptions_written = exceptions_text
        if regenerate and (catalogue_changed or exceptions_changed):
            refresh_attempted = True
            problems = _refresh_outputs()
            if problems:
                raise ValueError("catalogue check failed after edit:\n  " + "\n  ".join(problems))
    except Exception as exc:
        notes: list[str] = []
        _restore_if_unchanged(
            taxonomy_path, taxonomy_before,
            taxonomy_written[-1] if taxonomy_written else None, "the taxonomy", notes,
        )
        _restore_if_unchanged(
            catalogue_path, catalogue_before, catalogue_written,
            "the catalogue source", notes,
        )
        _restore_if_unchanged(
            exceptions_path, exceptions_before, exceptions_written,
            "the catalogue exceptions", notes,
        )
        if refresh_attempted:
            try:
                problems = _refresh_outputs()
            except Exception as refresh_exc:
                notes.append(
                    "regenerating the catalogue outputs after rollback failed, so the "
                    f"generated files may be inconsistent: {refresh_exc}"
                )
            else:
                if problems:
                    notes.append(
                        "the catalogue check still fails after rollback, so the generated "
                        "files may be inconsistent:\n  " + "\n  ".join(problems)
                    )
        try:
            exercises.reload_taxonomy()
        except Exception as reload_exc:
            notes.append(f"reloading the taxonomy after rollback failed: {reload_exc}")
        for note in notes:
            exc.add_note(note)
        raise
    if catalogue_changed:
        exercises.reload_taxonomy()
    return result

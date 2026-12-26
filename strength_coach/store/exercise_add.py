"""Edit the taxonomy and the selection-catalogue source safely.

This is the deterministic path behind the CLI exercise commands, the Exercises-tab add/edit
dialog and the catalogue slot-mapping and comparability editors. It writes the taxonomy with
the existing comment-preserving editor, updates `config/catalogue.v1.yaml` only for the
explicitly supplied judgmental fields, and can refresh the generated catalogue files. It
never invents a tax ordinal, pool position or pool name.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import yaml

from strength_coach.store import exercise_admin
from strength_coach.utils import catalogue_pools, config_write, exercises, paths, pattern_registry

TAX_AXES = ("axial", "systemic", "skill", "rom")
_UNSET = object()
_TOP_LEVEL = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*:")
_SECTION_ENTITY = re.compile(r"^  ([a-z0-9][a-z0-9_]*):\s*(?:#.*)?$")
_EXCEPTION_ENTITY = re.compile(r"^  ([a-z0-9][a-z0-9_]*):\s")
_LIST_ITEM = re.compile(r"^(\s*)-(\s+)(\S.*)$")
_SLOT_SESSION = re.compile(r"^  ([a-z0-9][a-z0-9_]*):(?:\s*\{\})?\s*(?:#.*)?$")
_SLOT_ENTRY = re.compile(r"^    ([a-z0-9][a-z0-9_]*):")
_POOL_HEADER = re.compile(r"^  ([a-z0-9][a-z0-9_]*):\s*(\[\])?\s*(?:#.*)?$")
_COMPARABILITY_CLASS = re.compile(
    r"^  ([A-Za-z0-9_]+):\s*(\[\])?\s*(?:#.*)?$"
)
_PAIR_FIRST = re.compile(r"^  - - ([a-z0-9][a-z0-9_]*)\s*(?:#.*)?$")
_PAIR_SECOND = re.compile(r"^    - ([a-z0-9][a-z0-9_]*)\s*(?:#.*)?$")


def _catalogue_path() -> Path:
    return paths.config_dir("catalogue.v1.yaml")


def _read_document() -> dict[str, Any]:
    path = _catalogue_path()
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def choices() -> dict[str, Any]:
    """The names and current values the catalogue editors may choose from."""
    doc = _read_document()
    pools = doc.get("pools") or {}
    parsed_pools = catalogue_pools.parse_pools({"pools": pools})
    slots = doc.get("slots") or {}
    usage: dict[str, list[str]] = {}
    for session_type, slot_map in slots.items():
        for slot, pool in (slot_map or {}).items():
            usage.setdefault(str(pool), []).append(f"{session_type}/{slot}")
    return {
        "pools": sorted(str(name) for name in pools),
        "pool_members": {
            str(name): list(pool.exercises) for name, pool in parsed_pools.items()
        },
        "pool_expanded": _pool_expanded(parsed_pools),
        "pool_families": {
            str(name): list(pool.families) for name, pool in parsed_pools.items()
        },
        "pool_usage": {name: sorted(values) for name, values in usage.items()},
        "load_basis": sorted(str(name) for name in (doc.get("load_basis") or {})),
        "inference": sorted(
            str(name) for name, values in (doc.get("inference") or {}).items()
            if isinstance(values, list)
        ),
        "slot_sessions": [
            str(name) for name in (doc.get("slots") or {}) if isinstance(name, str)
        ],
        "slots": slot_mappings(doc),
        "comparability_classes": ["A", "B", "C"],
        "comparability_pairs": comparability_pairs(doc),
        "tax_axes": list(TAX_AXES),
    }


def _pool_expanded(
    pools: Mapping[str, catalogue_pools.CataloguePool],
) -> dict[str, list[str]]:
    """Resolve each pool's effective candidate order, including family members.

    The candidate-pool order editor shows family-derived rows read-only, so the UI needs
    the same expansion the resolver uses. A broken or absent pattern registry must not take
    down the catalogue page: fall back to the explicit members, which are already validated;
    the build and catalogue checks report the configuration error separately.
    """
    explicit = {str(name): list(pool.exercises) for name, pool in pools.items()}
    if not any(pool.families for pool in pools.values()):
        return explicit
    try:
        entities = exercises.taxonomy().entities
        registry = pattern_registry.PatternRegistry.load(entities=entities)
    except Exception:  # the editor must render; checking is elsewhere
        return explicit
    expanded: dict[str, list[str]] = {}
    for name, pool in pools.items():
        try:
            expanded[str(name)] = list(
                catalogue_pools.expand_pool(pool, entities=entities, registry=registry)
            )
        except Exception:  # an invalid pool keeps its explicit members
            expanded[str(name)] = list(pool.exercises)
    return expanded


def catalogue_rows() -> dict[str, dict[str, Any]]:
    """Current catalogue values keyed by exercise id, for the edit dialog."""
    doc = _read_document()
    rows: dict[str, dict[str, Any]] = {}
    for exercise_id, tax in (doc.get("tax") or {}).items():
        rows.setdefault(str(exercise_id), {})["tax"] = {
            axis: tax.get(axis) for axis in TAX_AXES if isinstance(tax, dict)
        }
    for pool, raw_pool in (doc.get("pools") or {}).items():
        ids = catalogue_pools.parse_pool(str(pool), raw_pool).exercises
        for position, exercise_id in enumerate(ids, start=1):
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


def slot_mappings(doc: Mapping[str, Any] | None = None) -> list[dict[str, str]]:
    """Current session/slot-to-pool mappings from the catalogue source, in file order."""
    data = doc if doc is not None else _read_document()
    out: list[dict[str, str]] = []
    for session, slots in (data.get("slots") or {}).items():
        if not isinstance(slots, Mapping):
            continue
        for slot, pool in slots.items():
            out.append({"session": str(session), "slot": str(slot), "pool": str(pool)})
    return out


def comparability_pairs(doc: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
    """Current explicit comparability pairs with their class, in file order."""
    data = doc if doc is not None else _read_document()
    out: list[dict[str, Any]] = []
    for klass, pairs in (data.get("comparability_pairs") or {}).items():
        for pair in pairs or ():
            if (isinstance(pair, Sequence) and not isinstance(pair, str)
                    and len(pair) == 2):
                out.append({
                    "class": str(klass), "pair": [str(pair[0]), str(pair[1])],
                })
    return out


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


_POOL_SUBKEY = re.compile(
    r"^(?P<indent>\s*)(?P<key>exercises|families):(?P<rest>.*)$"
)


def _pool_block_end(lines: list[str], header: int, section_end: int) -> int:
    """Return the index one past the last line of one pool's mapping."""
    return next(
        (
            index for index in range(header + 1, section_end)
            if _POOL_HEADER.match(lines[index])
        ),
        section_end,
    )


def _pool_key_line(
    line: str, key: str,
) -> tuple[str, str | None, str] | None:
    """Parse a pool's `exercises`/`families` line.

    Returns `(indent, inline_list, comment)`; `inline_list` includes the brackets for
    an inline flow sequence and is None for a block-style or bare key.
    """
    match = _POOL_SUBKEY.match(line)
    if match is None or match.group("key") != key:
        return None
    indent = match.group("indent")
    rest = match.group("rest")
    stripped = rest.strip()
    if stripped.startswith("["):
        closing = stripped.find("]")
        if closing == -1:
            raise ValueError(f"unterminated inline {key} list on {line.strip()!r}")
        inline = stripped[: closing + 1]
        tail = stripped[closing + 1 :].strip()
        comment = tail if tail.startswith("#") else ""
        return indent, inline, comment
    comment = rest[rest.index("#") :].strip() if "#" in rest else ""
    return indent, None, comment


def _inline_pool_items(inline: str, where: str) -> list[str]:
    """Parse one inline flow list of pool member names."""
    try:
        value = yaml.safe_load(inline)
    except yaml.YAMLError as exc:
        raise ValueError(f"{where}: inline list is not valid YAML: {exc}") from exc
    if not isinstance(value, list):
        raise ValueError(f"{where}: inline list must be a list")
    items: list[str] = []
    for raw in value:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"{where}: entries must be non-empty strings")
        items.append(raw.strip())
    return items


def _pool_exercises_index(
    lines: list[str], header: int, block_end: int,
) -> int | None:
    """Return the pool's `exercises:` line index, if it has one."""
    return next(
        (
            index for index in range(header + 1, block_end)
            if _pool_key_line(lines[index], "exercises") is not None
        ),
        None,
    )


def _normalize_pool_exercises(
    lines: list[str], header: int, block_end: int, pool: str,
) -> tuple[int, int]:
    """Give one pool a block-style exercises list; return its line and new block end.

    Inline flow lists are rewritten to block form at the key's indentation, keeping
    the header's trailing comment. This lets the text editors treat every explicit
    member uniformly without changing the families list.
    """
    index = _pool_exercises_index(lines, header, block_end)
    if index is None:
        lines.insert(header + 1, "    exercises:")
        return header + 1, block_end + 1
    parsed = _pool_key_line(lines[index], "exercises")
    assert parsed is not None
    indent, inline, comment = parsed
    if inline is None:
        return index, block_end
    items = _inline_pool_items(inline, f"pools.{pool}.exercises")
    header_text = f"{indent}exercises:" + (f" {comment}" if comment else "")
    replacement = [header_text] + [f"{indent}- {item}" for item in items]
    lines[index : index + 1] = replacement
    return index, block_end + len(items)


def _pool_exercises_stop(
    lines: list[str], exercises_at: int, block_end: int,
) -> int:
    """Return where a pool's explicit exercises block ends."""
    return next(
        (
            index for index in range(exercises_at + 1, block_end)
            if _pool_key_line(lines[index], "families") is not None
        ),
        block_end,
    )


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
    scan_end = end
    if section == "pools":
        # Structured pool: descend into its own exercises: sub-list, bounded by the
        # next pool so an absent list can never be borrowed from a later pool.
        block_end = _pool_block_end(lines, header, end)
        header, block_end = _normalize_pool_exercises(
            lines, header, block_end, group
        )
        scan_end = block_end
    items: list[tuple[int, str, str]] = []
    index = header + 1
    while index < scan_end:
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
    prefix = items[0][1] if items else ("    - " if section == "pools" else "  - ")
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


def _remove_pool_exercises(text: str, item: str) -> tuple[str, bool]:
    """Remove one exercise from every pool's explicit exercises list.

    Both block and inline exercises lists are handled; a families list is never
    treated as explicit members. Inline lists are rewritten as block lists when an
    item is actually removed.
    """
    lines = text.splitlines()
    start, end = _section_bounds(lines, "pools")
    removed = False
    index = start + 1
    while index < end:
        header_match = _POOL_HEADER.match(lines[index])
        if header_match is None:
            index += 1
            continue
        pool = header_match.group(1)
        block_end = _pool_block_end(lines, index, end)
        exercises_at = _pool_exercises_index(lines, index, block_end)
        if exercises_at is None:
            index = block_end
            continue
        parsed = _pool_key_line(lines[exercises_at], "exercises")
        assert parsed is not None
        indent, inline, comment = parsed
        if inline is not None:
            items = _inline_pool_items(inline, f"pools.{pool}.exercises")
            if item not in items:
                index = block_end
                continue
            remaining = [value for value in items if value != item]
            header_text = f"{indent}exercises:" + (f" {comment}" if comment else "")
            replacement = [header_text] + [
                f"{indent}- {value}" for value in remaining
            ]
            lines[exercises_at : exercises_at + 1] = replacement
            delta = len(replacement) - 1
            end += delta
            index = block_end + delta
            removed = True
            continue
        stop = _pool_exercises_stop(lines, exercises_at, block_end)
        drop = [
            i for i in range(exercises_at + 1, stop)
            if (match := _LIST_ITEM.match(lines[i]))
            and match.group(3).strip() == item
        ]
        if drop:
            for i in reversed(drop):
                del lines[i]
            delta = len(drop)
            end -= delta
            index = block_end - delta
            removed = True
            continue
        index = block_end
    return "\n".join(lines) + "\n", removed


def _remove_from_section_lists(text: str, section: str, item: str) -> tuple[str, bool]:
    """Remove one item from every list group of a top-level section."""
    if section == "pools":
        return _remove_pool_exercises(text, item)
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
    # The generated inference document is cached for the import path; a catalogue edit
    # must not leave the old membership lists in memory.
    from strength_coach.ingest import sessions as sessions_module

    sessions_module.session_inference.cache_clear()
    return list(catalogue_tool.problems())


def _restore_if_unchanged(
    path: Path, before: str, written: str | None, label: str, notes: list[str],
    *, operation: str = "add",
) -> None:
    """Roll one file back to `before`, but only over the exact text this add wrote.

    If the file no longer holds what this operation wrote, someone else edited it
    during the operation (another process; in-process writers hold the config-write lock),
    and restoring the pre-edit snapshot would erase that edit. Leave it standing and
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
            f"the {operation}, so restoring the pre-{operation} snapshot would erase that edit"
        )


def _trailing_comment(line: str) -> str:
    """Return a line's trailing YAML comment, including its leading space."""
    _head, separator, tail = line.partition("#")
    return f" #{tail}" if separator else ""


def _validate_catalogue_text(text: str) -> None:
    """Reject edits whose YAML or structured pools would be invalid."""
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"the catalogue edit would not be valid YAML: {exc}") from exc
    if isinstance(document, Mapping):
        try:
            catalogue_pools.parse_pools(document)
        except catalogue_pools.CataloguePoolError as exc:
            raise ValueError(
                f"the catalogue edit would leave invalid pools: {exc}"
            ) from exc


def _edit_catalogue_source(mutate: Callable[[str], str], *, regenerate: bool) -> None:
    """Apply one checked catalogue-source edit, with rollback and optional regeneration."""
    path = _catalogue_path()
    before = path.read_text(encoding="utf-8") if path.exists() else ""
    after = mutate(before)
    if after == before:
        return
    _validate_catalogue_text(after)

    written: str | None = None
    refresh_attempted = False
    try:
        config_write.atomic_write_text(path, after)
        written = after
        if regenerate:
            refresh_attempted = True
            problems = _refresh_outputs()
            if problems:
                raise ValueError(
                    "catalogue check failed after edit:\n  " + "\n  ".join(problems)
                )
    except Exception as exc:
        notes: list[str] = []
        _restore_if_unchanged(
            path, before, written, "the catalogue source", notes, operation="edit",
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
                        "the catalogue check still fails after rollback, so the "
                        "generated files may be inconsistent:\n  " + "\n  ".join(problems)
                    )
        for note in notes:
            exc.add_note(note)
        raise


def _slot_section(lines: list[str]) -> tuple[int, int]:
    return _section_bounds(lines, "slots")


def _slot_block(
    lines: list[str], session: str, start: int, end: int,
) -> tuple[int, int] | None:
    header = next(
        (
            index for index in range(start + 1, end)
            if (match := _SLOT_SESSION.match(lines[index])) and match.group(1) == session
        ),
        None,
    )
    if header is None:
        return None
    block_end = next(
        (
            index for index in range(header + 1, end)
            if _SLOT_SESSION.match(lines[index])
        ),
        end,
    )
    return header, block_end


def _set_slot_pool_text(text: str, session: str, slot: str, pool: str | None) -> str:
    """Set or remove one `slots:` mapping without rewriting unrelated fields."""
    lines = text.splitlines()
    start, end = _slot_section(lines)
    block = _slot_block(lines, session, start, end)
    if block is None:
        raise ValueError(f"catalogue source has no {session!r} slot block")
    header, block_end = block
    existing = next(
        (
            index for index in range(header + 1, block_end)
            if (match := _SLOT_ENTRY.match(lines[index])) and match.group(1) == slot
        ),
        None,
    )
    if pool is None:
        if existing is None:
            return text
        del lines[existing]
    elif existing is not None:
        lines[existing] = f"    {slot}: {pool}" + _trailing_comment(lines[existing])
    else:
        if "{}" in lines[header]:
            lines[header] = f"  {session}:" + _trailing_comment(lines[header])
        start, end = _slot_section(lines)
        block = _slot_block(lines, session, start, end)
        if block is None:
            raise ValueError(f"catalogue source has no {session!r} slot block")
        header, block_end = block
        insert_at = block_end
        while insert_at > header + 1 and (
            not lines[insert_at - 1].strip()
            or lines[insert_at - 1].lstrip().startswith("#")
        ):
            insert_at -= 1
        lines.insert(insert_at, f"    {slot}: {pool}")

    start, end = _slot_section(lines)
    block = _slot_block(lines, session, start, end)
    if block is None:
        return "\n".join(lines) + "\n"
    header, block_end = block
    if (
        not any(_SLOT_ENTRY.match(lines[index]) for index in range(header + 1, block_end))
        and "{}" not in lines[header]
    ):
        lines[header] = f"  {session}: {{}}" + _trailing_comment(lines[header])
    return "\n".join(lines) + "\n"


def set_slot_pool(
    session: str, slot: str, pool: str | None, *, regenerate: bool = False,
) -> None:
    """Set or remove one session/slot candidate-pool mapping in the source."""
    with config_write.CONFIG_WRITE_LOCK:
        _set_slot_pool_locked(session, slot, pool, regenerate=regenerate)


def _set_slot_pool_locked(
    session: str, slot: str, pool: str | None, *, regenerate: bool,
) -> None:
    """Apply one slot mapping with the config-write lock already held."""
    session_name = str(session).strip()
    slot_name = str(slot).strip()
    doc = _read_document()
    slots = doc.get("slots") or {}
    if not isinstance(slots, Mapping) or session_name not in slots:
        known = ", ".join(sorted(str(name) for name in slots)) if isinstance(slots, Mapping) else ""
        raise ValueError(f"unknown session type {session_name!r}; known: {known}")
    if not exercise_admin.ID_RE.match(slot_name):
        raise ValueError("slot must be lower snake case and start with a letter or digit")
    pool_name = None if pool in (None, "") else str(pool).strip()
    if pool_name is not None and pool_name not in (doc.get("pools") or {}):
        known = ", ".join(sorted(str(key) for key in (doc.get("pools") or {})))
        raise ValueError(f"unknown candidate pool {pool_name!r}; known: {known}")
    current_slots = slots.get(session_name) or {}
    current = current_slots.get(slot_name) if isinstance(current_slots, Mapping) else None
    if current == pool_name:
        return
    if pool_name is None and current is None:
        return
    _edit_catalogue_source(
        lambda text: _set_slot_pool_text(text, session_name, slot_name, pool_name),
        regenerate=regenerate,
    )


def _set_pool_order_text(text: str, pool: str, members: Sequence[str]) -> str:
    """Replace one pool's ordered explicit members while preserving the rest."""
    lines = text.splitlines()
    start, end = _section_bounds(lines, "pools")
    header = next(
        (
            index for index in range(start + 1, end)
            if (match := _POOL_HEADER.match(lines[index])) and match.group(1) == pool
        ),
        None,
    )
    if header is None:
        raise ValueError(f"catalogue source has no {pool!r} candidate pool")
    block_end = _pool_block_end(lines, header, end)
    exercises_at, block_end = _normalize_pool_exercises(
        lines, header, block_end, pool
    )
    # Family entries are not explicit members; only exercises: items reorder.
    stop = _pool_exercises_stop(lines, exercises_at, block_end)
    item_indices = [
        index for index in range(exercises_at + 1, stop)
        if _LIST_ITEM.match(lines[index])
    ]
    if item_indices:
        first = _LIST_ITEM.match(lines[item_indices[0]])
        assert first is not None
        prefix = f"{first.group(1)}-{first.group(2)}"
        insert_at = item_indices[0]
        for index in reversed(item_indices):
            del lines[index]
        lines[insert_at:insert_at] = [f"{prefix}{member}" for member in members]
    else:
        parsed = _pool_key_line(lines[exercises_at], "exercises")
        assert parsed is not None
        indent = parsed[0]
        insert_at = exercises_at + 1
        lines[insert_at:insert_at] = [f"{indent}- {member}" for member in members]
    return "\n".join(lines) + "\n"


def set_pool_order(
    pool: str, members: Sequence[str], *, regenerate: bool = False,
) -> None:
    """Reorder the existing members of one candidate pool.

    The set of members is unchanged; add or remove membership through the exercise
    dialog. A no-op when the order already matches.
    """
    with config_write.CONFIG_WRITE_LOCK:
        _set_pool_order_locked(pool, members, regenerate=regenerate)


def _set_pool_order_locked(
    pool: str, members: Sequence[str], *, regenerate: bool,
) -> None:
    """Apply one candidate-pool order with the config-write lock already held."""
    pool_name = str(pool).strip()
    if isinstance(members, (str, bytes)) or not isinstance(members, Sequence):
        raise ValueError("members must be a list of exercise ids")
    doc = _read_document()
    pools = doc.get("pools") or {}
    if pool_name not in pools:
        known = ", ".join(sorted(str(key) for key in pools))
        raise ValueError(f"unknown candidate pool {pool_name!r}; known: {known}")
    current = list(
        catalogue_pools.parse_pool(pool_name, pools.get(pool_name)).exercises
    )
    desired = [str(item).strip() for item in members]
    if any(not item for item in desired):
        raise ValueError("pool order cannot contain a blank exercise id")
    if len(desired) != len(set(desired)):
        raise ValueError("pool order must not repeat an exercise")
    current_ids = [str(item) for item in current]
    if set(desired) != set(current_ids):
        raise ValueError(
            "pool order must contain exactly the same exercises; use the exercise dialog "
            "to add or remove membership"
        )
    entities = exercises.taxonomy().entities
    for exercise_id in desired:
        if exercise_id not in entities:
            raise ValueError(f"unknown exercise id {exercise_id!r}")
    if desired == current_ids:
        return
    _edit_catalogue_source(
        lambda text: _set_pool_order_text(text, pool_name, desired),
        regenerate=regenerate,
    )


def _comparability_classes(
    lines: list[str], start: int, end: int,
) -> list[tuple[int, int, str, bool]]:
    headers = [
        (index, match.group(1), bool(match.group(2)))
        for index in range(start + 1, end)
        if (match := _COMPARABILITY_CLASS.match(lines[index]))
    ]
    return [
        (
            header,
            headers[position + 1][0] if position + 1 < len(headers) else end,
            name,
            empty,
        )
        for position, (header, name, empty) in enumerate(headers)
    ]


def _remove_pair_text(text: str, first: str, second: str) -> tuple[str, bool]:
    """Remove every line-form entry for one comparability pair."""
    wanted = frozenset((first, second))
    lines = text.splitlines()
    start, end = _section_bounds(lines, "comparability_pairs")
    removed = False
    index = start + 1
    while index < end:
        first_match = _PAIR_FIRST.match(lines[index])
        second_match = _PAIR_SECOND.match(lines[index + 1]) if index + 1 < end else None
        if first_match and second_match and frozenset(
            (first_match.group(1), second_match.group(1))
        ) == wanted:
            del lines[index:index + 2]
            end -= 2
            removed = True
            continue
        index += 1
    if not removed:
        return text, False
    start, end = _section_bounds(lines, "comparability_pairs")
    for header, block_end, name, empty in _comparability_classes(lines, start, end):
        if empty:
            continue
        if not any(_PAIR_FIRST.match(lines[line]) for line in range(header + 1, block_end)):
            lines[header] = f"  {name}: []" + _trailing_comment(lines[header])
    return "\n".join(lines) + "\n", True


def _add_pair_text(text: str, klass: str, first: str, second: str) -> str:
    """Append one line-form pair to a class block, creating it when absent."""
    lines = text.splitlines()
    start, end = _section_bounds(lines, "comparability_pairs")
    blocks = _comparability_classes(lines, start, end)
    target = next((block for block in blocks if block[2] == klass), None)
    pair_lines = [f"  - - {first}", f"    - {second}"]
    if target is None:
        order = {"A": 0, "B": 1, "C": 2}
        insert_at = end
        for header, _block_end, name, _empty in blocks:
            if order.get(name, 99) > order.get(klass, 99):
                insert_at = header
                break
        lines[insert_at:insert_at] = [f"  {klass}:"] + pair_lines
        return "\n".join(lines) + "\n"
    header, block_end, _name, empty = target
    if empty:
        lines[header] = f"  {klass}:" + _trailing_comment(lines[header])
        lines[header + 1:header + 1] = pair_lines
        return "\n".join(lines) + "\n"
    insert_at = block_end
    while insert_at > header + 1 and (
        not lines[insert_at - 1].strip()
        or lines[insert_at - 1].lstrip().startswith("#")
    ):
        insert_at -= 1
    lines[insert_at:insert_at] = pair_lines
    return "\n".join(lines) + "\n"


def set_comparability_pair(
    klass: str, first: str, second: str, *, remove: bool = False,
    regenerate: bool = False,
) -> None:
    """Set, move, or remove one explicit comparability pair.

    The pair is unordered. Adding a pair that is configured in another class moves it;
    removing a pair that is not configured is a no-op.
    """
    with config_write.CONFIG_WRITE_LOCK:
        _set_comparability_pair_locked(
            klass, first, second, remove=remove, regenerate=regenerate,
        )


def _set_comparability_pair_locked(
    klass: str, first: str, second: str, *, remove: bool, regenerate: bool,
) -> None:
    """Apply one comparability-pair change with the config-write lock held."""
    class_name = str(klass).strip().upper()
    if class_name not in {"A", "B", "C"}:
        raise ValueError(f"comparability class must be A, B or C, got {klass!r}")
    first_id = str(first).strip()
    second_id = str(second).strip()
    if not first_id or not second_id:
        raise ValueError("a comparability pair needs two exercise ids")
    if first_id == second_id:
        raise ValueError("a comparability pair needs two different exercise ids")
    entities = exercises.taxonomy().entities
    for exercise_id in (first_id, second_id):
        if exercise_id not in entities:
            raise ValueError(f"unknown exercise id {exercise_id!r}")
    configured = next(
        (
            entry["class"].upper() for entry in comparability_pairs(_read_document())
            if frozenset(entry["pair"]) == frozenset((first_id, second_id))
        ),
        None,
    )
    if remove:
        if configured is None:
            return
        target_class = configured
    else:
        if configured == class_name:
            return
        target_class = class_name

    def mutate(text: str) -> str:
        result = text
        if configured is not None and (remove or configured != target_class):
            result, _removed = _remove_pair_text(result, first_id, second_id)
        if not remove:
            result = _add_pair_text(result, target_class, first_id, second_id)
        return result

    _edit_catalogue_source(mutate, regenerate=regenerate)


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
        _validate_catalogue_text(text)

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
    inference: Any = _UNSET,
    regenerate: bool = False,
) -> dict[str, Any]:
    """Edit one existing exercise and any explicitly changed catalogue fields.

    Omitted keyword arguments leave the catalogue untouched. `tax=None`/`tax={}` removes the
    tax entry; `pools` with `None` or `{}` removes pool membership (otherwise it is the complete
    desired membership mapping); `load_basis=None` removes the load-basis group; `inference`
    with `None` or `[]` removes all list memberships (otherwise it is the complete desired
    set of inference lists). Adding a complete tax entry also removes that id's stale
    `missing_tax` exception, which would otherwise make the catalogue check reject the edit.
    """
    with config_write.CONFIG_WRITE_LOCK:
        return _update_locked(
            entity_id, props, tax=tax, pools=pools, load_basis=load_basis,
            inference=inference, regenerate=regenerate,
        )


def _update_locked(
    entity_id: str,
    props: Mapping[str, Any],
    *,
    tax: Any,
    pools: Any,
    load_basis: Any,
    inference: Any,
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
    inference_names: Any = _UNSET
    if inference is not _UNSET:
        if inference is None:
            inference_names = ()
        elif isinstance(inference, (list, tuple)):
            names: list[str] = []
            seen: set[str] = set()
            for raw in inference:
                name = str(raw).strip()
                if not name or name in seen:
                    continue
                values = (doc.get("inference") or {}).get(name)
                if values is None:
                    known = ", ".join(sorted(str(key) for key in (doc.get("inference") or {})))
                    raise ValueError(f"unknown inference key {name!r}; known: {known}")
                if not isinstance(values, list):
                    raise ValueError(f"inference.{name} is not a list")
                names.append(name)
                seen.add(name)
            inference_names = tuple(names)
        else:
            raise ValueError("inference must be a list of inference list names")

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
    if inference_names is not _UNSET:
        text, _ = _remove_from_section_lists(text, "inference", entity_id)
        for name in inference_names:
            text = _insert_list_item(text, "inference", name, entity_id, None)
    if text != catalogue_before:
        _validate_catalogue_text(text)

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

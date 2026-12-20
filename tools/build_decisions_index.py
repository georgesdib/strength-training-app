#!/usr/bin/env python
"""Check or refresh the generated current-decision registry.

    python tools/build_decisions_index.py           # print the rendered index
    python tools/build_decisions_index.py --check   # exit 1 when stale
    python tools/build_decisions_index.py --write   # regenerate the document

The append-only register (docs/technical/decisions/DECISIONS.md) remains the historical
record; decisions.v1.yaml carries the current status and supersession links. This tool
validates the manifest against the register and renders only the current decisions.
"""

from __future__ import annotations

import argparse
import difflib
import re
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
REGISTER = ROOT / "docs" / "technical" / "decisions" / "DECISIONS.md"
MANIFEST = ROOT / "docs" / "technical" / "decisions" / "decisions.v1.yaml"
CURRENT = ROOT / "docs" / "technical" / "decisions" / "DECISIONS-CURRENT.md"
STALE_HINT = "run: python tools/build_decisions_index.py --write"
SCHEMA_VERSION = "1.0.0"
STATUSES = {"active", "partial", "superseded", "withdrawn"}
CHANGE_KINDS = {"superseded", "withdrawn"}
SUPERSEDED_HEADING = "## Superseded"
DECISION_RE = re.compile(r"DEC-[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d{2}")
REF_RE = re.compile(
    r"(?P<prefix>(?:DEC|ADR)-[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*)-"
    r"(?P<nums>\d{2,}(?:/\d{2,})*)(?!\d)"
)
SUPERSEDED_BY_RE = re.compile(
    r"superseded by\s*`?(DEC-[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)*-\d{2})",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DecisionRow:
    """One primary row from the append-only decision register."""

    id: str
    date: str
    decision: str
    why: str
    enforced: str
    note: str


def _table_cells(line: str) -> list[str]:
    """Split a Markdown table row without splitting pipes inside inline code."""
    text = line.strip()
    if not (text.startswith("|") and text.endswith("|")):
        return []
    cells: list[str] = []
    buf: list[str] = []
    in_code = False
    for char in text[1:-1]:
        if char == "`":
            in_code = not in_code
            buf.append(char)
        elif char == "|" and not in_code:
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(char)
    cells.append("".join(buf).strip())
    return cells


def _ids_in(text: str) -> list[str]:
    """Return DEC and ADR decision IDs, expanding shorthand such as DEC-X-01/02."""
    ids: list[str] = []
    for match in REF_RE.finditer(text):
        prefix = match.group("prefix")
        for number in match.group("nums").split("/"):
            ids.append(f"{prefix}-{number}")
    return ids


def _sort_key(decision_id: str) -> tuple[str, int]:
    """Sort decision IDs by namespace and numeric ordinal."""
    prefix, number = decision_id.rsplit("-", 1)
    return prefix, int(number)


def primary_rows() -> dict[str, DecisionRow]:
    """Return the primary decision rows keyed by ID from the register."""
    rows: dict[str, DecisionRow] = {}
    for line in REGISTER.read_text(encoding="utf-8").splitlines():
        if line.strip() == SUPERSEDED_HEADING:
            break
        if not line.startswith("| `DEC-"):
            continue
        cells = _table_cells(line)
        if len(cells) != 5:
            continue
        match = DECISION_RE.search(cells[0])
        if not match:
            continue
        decision_id = match.group(0)
        if decision_id in rows:
            raise ValueError(f"duplicate primary decision id: {decision_id}")
        note = cells[0][match.end():].strip()
        if note.startswith("`"):
            note = note[1:].strip()
        if note.startswith("(") and note.endswith(")"):
            note = note[1:-1].strip()
        rows[decision_id] = DecisionRow(
            decision_id, cells[1], cells[2], cells[3], cells[4], note,
        )
    return rows


def superseded_rows() -> list[tuple[list[str], list[str], bool]]:
    """Return (old IDs, new IDs, withdrawn) for every 4-column superseded row."""
    rows: list[tuple[list[str], list[str], bool]] = []
    for line in REGISTER.read_text(encoding="utf-8").splitlines():
        cells = _table_cells(line)
        if len(cells) != 4:
            continue
        old_ids = [item for item in _ids_in(cells[0]) if item.startswith("DEC-")]
        if not old_ids:
            continue
        new_ids = _ids_in(cells[1])
        withdrawn = not new_ids and "withdrawn" in cells[1].lower()
        rows.append((old_ids, new_ids, withdrawn))
    return rows


def load_manifest() -> dict[str, dict]:
    """Load the YAML manifest and return its decisions mapping."""
    data = yaml.safe_load(MANIFEST.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("decisions manifest must be a mapping")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"decisions manifest schema_version must be {SCHEMA_VERSION!r}")
    decisions = data.get("decisions")
    if not isinstance(decisions, dict):
        raise ValueError("decisions manifest needs a decisions mapping")
    return decisions


def validate() -> list[str]:
    """Return human-readable manifest and register consistency problems."""
    try:
        rows = primary_rows()
        manifest = load_manifest()
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [str(exc)]

    problems: list[str] = []
    known = set(rows)
    missing = sorted(known - set(manifest))
    extra = sorted(set(manifest) - known)
    if missing:
        problems.append("missing manifest entries: " + ", ".join(missing))
    if extra:
        problems.append("manifest entries not in register: " + ", ".join(extra))

    for decision_id, entry in manifest.items():
        if not isinstance(entry, dict):
            problems.append(f"{decision_id}: entry must be a mapping")
            continue
        status = entry.get("status")
        changes = entry.get("changes", [])
        if status not in STATUSES:
            problems.append(f"{decision_id}: unknown status {status!r}")
            continue
        if not isinstance(changes, list):
            problems.append(f"{decision_id}: changes must be a list")
            continue
        if status == "active" and changes:
            problems.append(f"{decision_id}: active decision has changes")
        if status != "active" and not changes:
            problems.append(f"{decision_id}: {status} decision has no changes")
        for change in changes:
            if not isinstance(change, dict):
                problems.append(f"{decision_id}: change must be a mapping")
                continue
            kind = change.get("kind")
            if kind not in CHANGE_KINDS:
                problems.append(f"{decision_id}: unknown change kind {kind!r}")
                continue
            clause = change.get("clause")
            if clause is not None and (not isinstance(clause, str) or not clause.strip()):
                problems.append(f"{decision_id}: clause must be a non-empty string")
            by = change.get("by")
            if kind == "superseded":
                if not isinstance(by, str) or not by.strip():
                    problems.append(f"{decision_id}: superseded change has no by")
                elif not change.get("external") and by not in known:
                    problems.append(f"{decision_id}: unknown superseding decision {by}")
                external = change.get("external")
                if external is not None and (
                    not isinstance(external, str) or not external.strip()
                ):
                    problems.append(f"{decision_id}: external source must be a non-empty string")
            else:
                if by is not None:
                    problems.append(f"{decision_id}: withdrawn change must not have by")
                if change.get("external") is not None:
                    problems.append(f"{decision_id}: withdrawn change must not have external")

        if status == "partial":
            for change in changes:
                if isinstance(change, dict) and not change.get("clause"):
                    problems.append(f"{decision_id}: partial change has no clause")
        elif status == "superseded":
            if any(
                isinstance(change, dict) and change.get("kind") != "superseded"
                for change in changes
            ):
                problems.append(f"{decision_id}: superseded needs superseded changes")
            if not any(
                isinstance(change, dict)
                and change.get("kind") == "superseded"
                and not change.get("clause")
                for change in changes
            ):
                problems.append(f"{decision_id}: superseded needs a clause-less superseded change")
        elif status == "withdrawn" and any(
            isinstance(change, dict)
            and (change.get("kind") != "withdrawn" or change.get("clause"))
            for change in changes
        ):
            problems.append(f"{decision_id}: withdrawn needs clause-less withdrawn changes")

    for old_ids, new_ids, withdrawn in superseded_rows():
        for old_id in old_ids:
            entry = manifest.get(old_id)
            if not isinstance(entry, dict):
                problems.append(f"{old_id}: superseded row has no manifest entry")
                continue
            changes = entry.get("changes", [])
            if not isinstance(changes, list):
                continue
            if withdrawn:
                if not any(
                    isinstance(change, dict) and change.get("kind") == "withdrawn"
                    for change in changes
                ):
                    problems.append(f"{old_id}: superseded row says withdrawn but manifest does not")
                continue
            if not new_ids:
                problems.append(f"{old_id}: superseded row has no target and is not withdrawn")
                continue
            have = {
                change.get("by")
                for change in changes
                if isinstance(change, dict) and change.get("kind") == "superseded"
            }
            for target in new_ids:
                if target not in have:
                    problems.append(
                        f"{old_id}: superseded row target {target} is missing from manifest"
                    )

    for decision_id, row in rows.items():
        text = " ".join((row.note, row.decision, row.why, row.enforced)).replace("*", "")
        for target in sorted(set(SUPERSEDED_BY_RE.findall(text))):
            entry = manifest.get(decision_id)
            if not isinstance(entry, dict):
                continue
            changes = entry.get("changes", [])
            if not isinstance(changes, list):
                continue
            have = {
                change.get("by")
                for change in changes
                if isinstance(change, dict) and change.get("kind") == "superseded"
            }
            if target not in have:
                problems.append(
                    f"{decision_id}: row says superseded by {target} but manifest does not"
                )

    for decision_id, row in rows.items():
        text = " ".join((row.note, row.decision)).replace("*", "")
        for clause in re.split(r"(?<=[.;])\s+", text):
            if not re.match(r"(?:this\s+)?supersedes\b", clause.strip(), re.IGNORECASE):
                continue
            for target in sorted(set(DECISION_RE.findall(clause))):
                entry = manifest.get(target)
                if not isinstance(entry, dict):
                    continue
                changes = entry.get("changes", [])
                if not isinstance(changes, list):
                    continue
                superseders = {
                    change.get("by")
                    for change in changes
                    if isinstance(change, dict) and change.get("kind") == "superseded"
                }
                if decision_id not in superseders:
                    problems.append(
                        f"{decision_id}: says it supersedes {target} but manifest does not"
                    )
    return problems


def render() -> str:
    """Render the current-decision registry from the validated manifest."""
    problems = validate()
    if problems:
        raise ValueError("invalid decision manifest:\n" + "\n".join(problems))
    rows = primary_rows()
    manifest = load_manifest()
    counts = {status: 0 for status in STATUSES}
    current: list[str] = []
    for decision_id, entry in manifest.items():
        status = str(entry["status"])
        counts[status] += 1
        if status in {"active", "partial"}:
            current.append(decision_id)
    current.sort(key=_sort_key)
    groups: dict[str, list[str]] = defaultdict(list)
    for decision_id in current:
        prefix, _ = decision_id.rsplit("-", 1)
        groups[prefix].append(decision_id)
    historical = counts["superseded"] + counts["withdrawn"]
    lines = [
        "<!-- Generated by tools/build_decisions_index.py; do not edit by hand. -->",
        "",
        "# CURRENT DECISIONS",
        "",
        "This is the current decision registry, generated from [decisions.v1.yaml](decisions.v1.yaml) and the append-only [decision log](DECISIONS.md). It lists every decision whose status is `active` or `partial`; fully superseded and withdrawn decisions remain in the log. A partial entry names only the clauses that are no longer current; the full reasoning is in the log.",
        "",
        f"**{len(current)} current decisions** — {counts['active']} active, "
        f"{counts['partial']} partially superseded or withdrawn; **{historical} historical** "
        "(superseded or withdrawn) remain in the log only.",
        "",
    ]
    for prefix in sorted(groups):
        lines.append(f"## {prefix}")
        lines.append("")
        for decision_id in groups[prefix]:
            row = rows[decision_id]
            lines.append(f"- **`{decision_id}`** ({row.date}) — {row.decision}")
            if row.note and not (
                manifest[decision_id].get("changes") and "superseded" in row.note.lower()
            ):
                lines.append(f"  - Register note: {row.note}")
            for change in manifest[decision_id].get("changes", []):
                if change["kind"] == "superseded":
                    target = f"`{change['by']}`"
                    if change.get("external"):
                        target += f" ({change['external']})"
                    lines.append(f"  - Superseded in part: {change['clause']} → {target}")
                else:
                    lines.append(f"  - Withdrawn in part: {change['clause']}")
        lines.append("")
    lines.extend([
        "## History",
        "",
        "Fully superseded and withdrawn decisions are kept in the append-only [decision log](DECISIONS.md). Check it before proposing a rule again; a withdrawn or superseded rule can only return through a new decision row.",
    ])
    return "\n".join(lines).rstrip() + "\n"


def check() -> int:
    """Exit nonzero when the generated document differs from the manifest."""
    try:
        rendered = render()
    except ValueError as exc:
        print(exc)
        return 1
    text = CURRENT.read_text(encoding="utf-8") if CURRENT.exists() else ""
    if text == rendered:
        print("current decision registry is current")
        return 0
    print(
        "\n".join(
            difflib.unified_diff(
                text.splitlines(), rendered.splitlines(), fromfile=str(CURRENT), tofile="generated",
                lineterm="",
            )
        )
    )
    print(STALE_HINT)
    return 1


def write() -> int:
    """Regenerate the current-decision document from the manifest."""
    try:
        rendered = render()
    except ValueError as exc:
        print(exc)
        return 1
    if CURRENT.exists() and CURRENT.read_text(encoding="utf-8") == rendered:
        print("current decision registry is already current")
        return 0
    CURRENT.write_text(rendered, encoding="utf-8")
    print(f"updated {CURRENT.relative_to(ROOT)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the generator, check or write mode and return the process status."""
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="fail when the document is stale")
    group.add_argument("--write", action="store_true", help="regenerate the document")
    args = parser.parse_args(argv)
    if args.check:
        return check()
    if args.write:
        return write()
    try:
        print(render(), end="")
    except ValueError as exc:
        print(exc)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

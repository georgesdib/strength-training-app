#!/usr/bin/env python
"""Check or refresh the generated current-register views.

    python tools/build_register_indexes.py           # print the rendered views
    python tools/build_register_indexes.py --check   # exit 1 when a view is stale
    python tools/build_register_indexes.py --write   # regenerate every view

The full registers remain the historical record; the status manifests in
docs/technical/ carry current status and supersession links. This tool validates each
manifest against its register and renders only the current decisions, open questions
and limitations.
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
OPEN_QUESTIONS = ROOT / "docs" / "technical" / "reference" / "OPEN-QUESTIONS.md"
OPEN_QUESTIONS_MANIFEST = ROOT / "docs" / "technical" / "reference" / "open-questions.v1.yaml"
OPEN_QUESTIONS_CURRENT = ROOT / "docs" / "technical" / "reference" / "OPEN-QUESTIONS-CURRENT.md"
LIMITATIONS = ROOT / "docs" / "technical" / "reference" / "LIMITATIONS-REGISTER.md"
LIMITATIONS_MANIFEST = ROOT / "docs" / "technical" / "reference" / "limitations.v1.yaml"
LIMITATIONS_CURRENT = ROOT / "docs" / "technical" / "reference" / "LIMITATIONS-CURRENT.md"
STALE_HINT = "run: python tools/build_register_indexes.py --write"
SCHEMA_VERSION = "1.0.0"
STATUSES = {"active", "partial", "superseded", "withdrawn", "archived"}
QUESTION_STATUSES = {"open", "deferred", "closed"}
CURRENT_QUESTION_STATUSES = {"open", "deferred"}
LIMITATION_STATUSES = {
    "open", "accepted", "documented", "mitigated", "closed", "retired",
}
CURRENT_LIMITATION_STATUSES = {"open", "accepted", "documented", "mitigated"}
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
        if status in {"active", "archived"} and changes:
            problems.append(f"{decision_id}: {status} decision has changes")
        if status not in {"active", "archived"} and not changes:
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


def open_question_sections() -> dict[str, tuple[str, str]]:
    """Return live question sections keyed by Q ID as (title, body)."""
    lines = OPEN_QUESTIONS.read_text(encoding="utf-8").splitlines()
    sections: dict[str, tuple[str, str]] = {}
    index = 0
    while index < len(lines):
        match = re.match(r"^## (Q\d+)\.\s*(.*)$", lines[index])
        if not match:
            index += 1
            continue
        question_id, title = match.group(1), match.group(2).strip()
        body: list[str] = []
        cursor = index + 1
        while (
            cursor < len(lines)
            and not lines[cursor].startswith("## ")
            and lines[cursor].strip() != "---"
        ):
            body.append(lines[cursor])
            cursor += 1
        while body and not body[-1].strip():
            body.pop()
        if question_id in sections:
            raise ValueError(f"duplicate live question: {question_id}")
        sections[question_id] = (title, "\n".join(body).strip())
        index = cursor
    return sections


def closed_question_ids() -> list[str]:
    """Return question IDs listed in the closed-question table."""
    ids: list[str] = []
    for line in OPEN_QUESTIONS.read_text(encoding="utf-8").splitlines():
        if not line.startswith("| Q"):
            continue
        cells = _table_cells(line)
        if len(cells) != 4:
            continue
        ids.extend(re.findall(r"Q\d+", cells[0]))
    return ids


def load_open_questions_manifest() -> dict[str, str]:
    """Load the open-questions manifest and return its status mapping."""
    data = yaml.safe_load(OPEN_QUESTIONS_MANIFEST.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("open-questions manifest must be a mapping")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("open-questions manifest schema_version is wrong")
    questions = data.get("questions")
    if not isinstance(questions, dict):
        raise ValueError("open-questions manifest needs a questions mapping")
    return {str(key): str(value) for key, value in questions.items()}


def validate_open_questions() -> list[str]:
    """Return open-questions manifest and register consistency problems."""
    try:
        sections = open_question_sections()
        closed = closed_question_ids()
        manifest = load_open_questions_manifest()
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [str(exc)]

    problems: list[str] = []
    duplicates = sorted({qid for qid in closed if closed.count(qid) > 1})
    if duplicates:
        problems.append("duplicate closed question ids: " + ", ".join(duplicates))
    closed_ids = set(closed)
    overlap = sorted(set(sections) & closed_ids)
    if overlap:
        problems.append("questions both live and closed: " + ", ".join(overlap))
    known = set(sections) | closed_ids
    missing = sorted(known - set(manifest))
    extra = sorted(set(manifest) - known)
    if missing:
        problems.append("missing question manifest entries: " + ", ".join(missing))
    if extra:
        problems.append("question manifest entries not in register: " + ", ".join(extra))
    for qid, status in manifest.items():
        if status not in QUESTION_STATUSES:
            problems.append(f"{qid}: unknown question status {status!r}")
        if qid in sections and status not in CURRENT_QUESTION_STATUSES:
            problems.append(f"{qid}: live question has status {status!r}")
        if qid in closed_ids and status != "closed":
            problems.append(f"{qid}: closed table question has status {status!r}")
    return problems


def limitation_rows() -> dict[str, list[str]]:
    """Return limitation table rows keyed by LIM ID."""
    rows: dict[str, list[str]] = {}
    for line in LIMITATIONS.read_text(encoding="utf-8").splitlines():
        cells = _table_cells(line)
        if len(cells) != 5 or not re.fullmatch(r"LIM-\d+", cells[0]):
            continue
        if cells[0] in rows:
            raise ValueError(f"duplicate limitation id: {cells[0]}")
        rows[cells[0]] = cells
    return rows


def _limitation_status(cell: str) -> str:
    """Return the normalized leading status word of a limitation status cell."""
    stripped = cell.lstrip("*_` ").strip()
    match = re.match(r"[A-Za-z]+", stripped)
    if not match:
        raise ValueError(f"limitation status has no leading word: {cell!r}")
    return match.group(0).lower()


def load_limitations_manifest() -> dict[str, str]:
    """Load the limitations manifest and return its status mapping."""
    data = yaml.safe_load(LIMITATIONS_MANIFEST.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("limitations manifest must be a mapping")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("limitations manifest schema_version is wrong")
    limitations = data.get("limitations")
    if not isinstance(limitations, dict):
        raise ValueError("limitations manifest needs a limitations mapping")
    return {str(key): str(value) for key, value in limitations.items()}


def validate_limitations() -> list[str]:
    """Return limitations manifest and register consistency problems."""
    try:
        rows = limitation_rows()
        manifest = load_limitations_manifest()
    except (OSError, ValueError, yaml.YAMLError) as exc:
        return [str(exc)]

    problems: list[str] = []
    known = set(rows)
    missing = sorted(known - set(manifest))
    extra = sorted(set(manifest) - known)
    if missing:
        problems.append("missing limitation manifest entries: " + ", ".join(missing))
    if extra:
        problems.append("limitation manifest entries not in register: " + ", ".join(extra))
    for lim_id, status in manifest.items():
        if status not in LIMITATION_STATUSES:
            problems.append(f"{lim_id}: unknown limitation status {status!r}")
            continue
        if lim_id in rows:
            table_status = _limitation_status(rows[lim_id][2])
            if table_status != status:
                problems.append(
                    f"{lim_id}: manifest status {status!r} does not match table {table_status!r}"
                )
    return problems


def render_open_questions() -> str:
    """Render the current open/deferred questions from the validated manifest."""
    problems = validate_open_questions()
    if problems:
        raise ValueError("invalid open-questions manifest:\n" + "\n".join(problems))
    sections = open_question_sections()
    manifest = load_open_questions_manifest()
    counts = {status: 0 for status in QUESTION_STATUSES}
    for status in manifest.values():
        counts[status] += 1
    current_ids = sorted(
        (qid for qid, status in manifest.items() if status in CURRENT_QUESTION_STATUSES),
        key=lambda qid: int(qid[1:]),
    )
    lines = [
        "<!-- Generated by tools/build_register_indexes.py; do not edit by hand. -->",
        "",
        "# CURRENT OPEN QUESTIONS",
        "",
        "Generated from [open-questions.v1.yaml](open-questions.v1.yaml) and the full [open questions register](OPEN-QUESTIONS.md). It lists open and deferred questions; closed questions remain in the full register.",
        "",
        f"**{len(current_ids)} current question"
        f"{'s' if len(current_ids) != 1 else ''}** — {counts['open']} open, "
        f"{counts['deferred']} deferred; **{counts['closed']} closed** remain in the full register.",
        "",
    ]
    for qid in current_ids:
        title, body = sections[qid]
        lines.append(f"## {qid}. {title}")
        lines.append("")
        lines.append(f"**Status:** {manifest[qid]}")
        lines.append("")
        if body:
            lines.append(body)
            lines.append("")
    if not current_ids:
        lines.append("No open or deferred questions.")
        lines.append("")
    lines.extend([
        "## History",
        "",
        "Closed questions are kept in the [open questions register](OPEN-QUESTIONS.md). Check it before reopening one; reopening is a new decision, not an edit.",
    ])
    return "\n".join(lines).rstrip() + "\n"


def render_limitations() -> str:
    """Render the current limitations from the validated manifest."""
    problems = validate_limitations()
    if problems:
        raise ValueError("invalid limitations manifest:\n" + "\n".join(problems))
    rows = limitation_rows()
    manifest = load_limitations_manifest()
    counts = {status: 0 for status in LIMITATION_STATUSES}
    for status in manifest.values():
        counts[status] += 1
    current_ids = sorted(
        (lim_id for lim_id, status in manifest.items() if status in CURRENT_LIMITATION_STATUSES),
        key=lambda lim_id: int(lim_id.split("-")[1]),
    )
    historical = counts["closed"] + counts["retired"]
    lines = [
        "<!-- Generated by tools/build_register_indexes.py; do not edit by hand. -->",
        "",
        "# CURRENT LIMITATIONS",
        "",
        "Generated from [limitations.v1.yaml](limitations.v1.yaml) and the full [limitations register](LIMITATIONS-REGISTER.md). It lists limitations whose status is open, accepted, documented or mitigated; closed and retired limitations remain in the full register.",
        "",
        f"**{len(current_ids)} current limitations** — {counts['open']} open, "
        f"{counts['accepted']} accepted, {counts['documented']} documented, "
        f"{counts['mitigated']} mitigated; **{historical} closed or retired** "
        "remain in the full register only.",
        "",
        "| ID | limitation | status | source | revisit when |",
        "|---|---|---|---|---|",
    ]
    for lim_id in current_ids:
        cells = [cell.replace("|", "\\|") for cell in rows[lim_id]]
        lines.append("| " + " | ".join(cells) + " |")
    lines.extend([
        "",
        "## History",
        "",
        "Closed and retired limitations are kept in the [limitations register](LIMITATIONS-REGISTER.md). Do not silently delete one; add a superseding row if its scope changes.",
    ])
    return "\n".join(lines).rstrip() + "\n"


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
    archived = counts["archived"]
    lines = [
        "<!-- Generated by tools/build_register_indexes.py; do not edit by hand. -->",
        "",
        "# CURRENT DECISIONS",
        "",
        "This is the current invariant-decision registry, generated from [decisions.v1.yaml](decisions.v1.yaml) and the append-only [decision log](DECISIONS.md). It lists every recorded decision whose status is `active` or `partial`; archived legacy records, fully superseded decisions and withdrawn decisions remain in the log. A partial entry names only the clauses that are no longer current; the full reasoning is in the log. Config values quoted in an old row are historical context: the owning config, rules document and tests are authoritative, and changing them does not require a new decision.",
        "",
        f"**{len(current)} current decisions** — {counts['active']} active, "
        f"{counts['partial']} partially superseded or withdrawn; **{archived} archived records** "
        f"and **{historical} historical** (superseded or withdrawn) remain in the log only.",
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
        "Fully superseded and withdrawn decisions, and archived legacy records, are kept in the append-only [decision log](DECISIONS.md). Archived records are reference-only configuration or implementation notes, not current decisions. Check the log before proposing a rule again; a withdrawn or superseded rule can only return through a new decision row.",
    ])
    return "\n".join(lines).rstrip() + "\n"


def _targets():
    """Return the label, path and renderer for every generated current view."""
    return (
        ("current decision registry", CURRENT, render),
        ("current open questions", OPEN_QUESTIONS_CURRENT, render_open_questions),
        ("current limitations", LIMITATIONS_CURRENT, render_limitations),
    )


def check() -> int:
    """Exit nonzero when any generated current view differs from its manifest."""
    failed = False
    for label, path, renderer in _targets():
        try:
            rendered = renderer()
        except ValueError as exc:
            print(exc)
            failed = True
            continue
        text = path.read_text(encoding="utf-8") if path.exists() else ""
        if text == rendered:
            print(f"{label} is current")
            continue
        failed = True
        print(
            "\n".join(
                difflib.unified_diff(
                    text.splitlines(), rendered.splitlines(), fromfile=str(path),
                    tofile="generated", lineterm="",
                )
            )
        )
        print(STALE_HINT)
    return 1 if failed else 0


def write() -> int:
    """Regenerate every current register view from its manifest."""
    failed = False
    for label, path, renderer in _targets():
        try:
            rendered = renderer()
        except ValueError as exc:
            print(exc)
            failed = True
            continue
        if path.exists() and path.read_text(encoding="utf-8") == rendered:
            print(f"{label} is already current")
            continue
        path.write_text(rendered, encoding="utf-8")
        print(f"updated {path.relative_to(ROOT)}")
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    """Run the generator, check or write mode for all current views."""
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="fail when a view is stale")
    group.add_argument("--write", action="store_true", help="regenerate every view")
    args = parser.parse_args(argv)
    if args.check:
        return check()
    if args.write:
        return write()
    failed = False
    for label, path, renderer in _targets():
        try:
            rendered = renderer()
        except ValueError as exc:
            print(exc)
            failed = True
            continue
        print(f"<!-- {label}: {path.relative_to(ROOT)} -->")
        print(rendered, end="")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

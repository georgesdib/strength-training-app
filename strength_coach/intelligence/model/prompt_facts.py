"""Prompt-sized projection of one capability envelope.

The envelope is the contract: MCP, the iOS facade, the panels and the chat raw-data
disclosure all get every row. A chat prompt does not need every row, and the dossier cap is
18k characters, so a block is compacted to a fixed per-block budget before it is serialised.

Nothing here changes a number. A block that does not fit loses its lowest-priority keys or
the tail of an array, and says so in a `compacted` marker. Priority is per capability and
declared below; an unlisted capability keeps its insertion order, so a new capability is
compacted from the back rather than silently dropped.
"""

from __future__ import annotations

import json
from typing import Any

from strength_coach.intelligence.envelope import Envelope
from strength_coach.intelligence.model.narrative import narrative_facts

#: Per-block ceiling, chosen so seven dossier blocks plus the header and the latest duration
#: stay under the chat dossier cap of 18,000 characters.
PER_BLOCK_CHARS = 2_400

#: Room kept for the abstention strings and the citation ids, which must never be truncated
#: away: they are what makes an incomplete answer honest.
MAX_LIST_ITEMS = 3
MAX_LIST_CHARS = 200
MAX_EVIDENCE_IDS = 6

#: Characters reserved for the compacted marker: it only appears when something was cut, and it
#: grows with the number of cut keys, so the budget is kept honest by reserving room up front.
_MARKER_RESERVE = 220

#: Headline aggregates first, row-level detail last. Order is the compaction order: a key that
#: does not fit is dropped, and the tail of an array is omitted before the array itself is.
FACT_PRIORITY: dict[str, tuple[str, ...]] = {
    # Volume is last on purpose: at ~1.5k characters it is the one key large enough to consume the
    # whole block, and when it sat second a 2,400-character budget kept *less* than a 2,000 one.
    "get_weekly_review": (
        "activity",
        "adherence",
        "sessions",
        "readiness",
        "programme",
        "progression",
        "volume",
    ),
    "get_training_overview": (
        "attendance",
        "volume",
        "strength_trend",
        "readiness_coverage",
        "feedback_coverage",
        "deload",
    ),
    "get_readiness_history": ("score_series",),
    "get_adherence_analysis": (
        "totals",
        "adherence",
        "coverage",
        "periods",
        "exercises",
        "workouts",
    ),
    "get_programme_block_summary": (
        "window",
        "regime",
        "deload",
        "breaks",
        "attendance",
        "settings",
    ),
    "get_prescription": ("prescription", "items", "modifiers", "rule_refs"),
    # Session detail is the largest envelope (~76k: adherence 41k, VBT 29k). The dose and the
    # planned-versus-performed comparison answer "was it as hard as prescribed"; the per-set VBT
    # table is the first thing worth losing.
    "get_session_details": (
        "session",
        "dose",
        "adherence",
        "feedback",
        "quality",
        "strength",
        "vbt",
    ),
    "get_longevity_assessment": ("last_week", "current_week", "vo2max"),
}


def _size(value: object) -> int:
    """Serialised length of one value, the same measure the dossier cap uses."""
    return len(json.dumps(value, default=str, ensure_ascii=False))


def _fit(value: object, room: int) -> tuple[Any | None, int, int]:
    """Trim one value to a character room, keeping the order the capability produced.

    Args:
        value: A fact value; only a list or a mapping can be trimmed.
        room: Characters available for the trimmed value, brackets included.

    Returns:
        The trimmed value or None when not even one row fits, the characters used, and how
        many rows or entries were left out.
    """
    if room <= 2:
        return None, 0, 0
    # An entry that does not fit is skipped rather than ending the walk: one oversized row (a
    # single exercise's full set list, say) must not hide the small rows behind it.
    if isinstance(value, list):
        rows: list[Any] = []
        used = 2
        for item in value:
            size = _size(item) + 2
            if used + size > room:
                continue
            rows.append(item)
            used += size
        if not rows:
            return None, 0, 0
        return rows, used, len(value) - len(rows)
    if isinstance(value, dict):
        entries: dict[str, Any] = {}
        used = 2
        for name, item in value.items():
            size = _size({name: item}) + 2
            if used + size > room:
                continue
            entries[name] = item
            used += size
        if not entries:
            return None, 0, 0
        return entries, used, len(value) - len(entries)
    return None, 0, 0


def prompt_facts(envelope: Envelope, *, budget: int = PER_BLOCK_CHARS) -> dict[str, Any]:
    """One envelope as a block that fits a prompt budget.

    Keeps the fact keys in declared priority order until the budget is spent, truncates the
    tail of an oversized array instead of dropping it outright, and always keeps `missing`,
    `limitations` and the citation ids. The returned mapping names what was cut so the model
    can say what it is not seeing.

    Args:
        envelope: The capability envelope to project.
        budget: Maximum serialised characters for the whole block.

    Returns:
        A mapping with the same fact keys, a compacted marker when anything was cut, and no
        change to any retained value.
    """
    source = narrative_facts(envelope)
    facts = dict(source.get("facts") or {})
    capability = source.get("capability")
    declared = FACT_PRIORITY.get(str(capability), ())
    ordered = [key for key in declared if key in facts]
    ordered.extend(key for key in facts if key not in declared)

    missing = [str(item)[:MAX_LIST_CHARS] for item in (source.get("missing") or [])][:MAX_LIST_ITEMS]
    limitations = [str(item)[:MAX_LIST_CHARS] for item in (source.get("limitations") or [])][
        :MAX_LIST_ITEMS
    ]
    evidence_ids = [str(item) for item in (source.get("evidence_ids") or [])][:MAX_EVIDENCE_IDS]

    head: dict[str, Any] = {
        "capability": capability,
        "status": source.get("status"),
        "period": source.get("period"),
    }
    kept: dict[str, Any] = {}
    dropped: list[str] = []
    omitted: dict[str, int] = {}

    def _block() -> dict[str, Any]:
        block: dict[str, Any] = dict(head)
        block["facts"] = kept
        block["missing"] = missing
        block["limitations"] = limitations
        block["evidence_ids"] = evidence_ids
        if dropped or omitted:
            block["compacted"] = {
                "dropped_keys": dropped,
                "omitted": omitted,
                "note": (
                    "tail rows or entries omitted to fit the prompt; the envelope keeps the "
                    "full set"
                ),
            }
        return block

    def _shrink(key: str) -> bool:
        """Shorten one value by its last row or entry, keeping the produced order."""
        value = kept.get(key)
        if isinstance(value, list) and value:
            kept[key] = value[:-1]
        elif isinstance(value, dict) and value:
            kept[key] = dict(list(value.items())[:-1])
        else:
            return False
        omitted[key] = omitted.get(key, 0) + 1
        if not kept[key]:
            kept.pop(key, None)
            omitted.pop(key, None)
            if key not in dropped:
                dropped.append(key)
        return True

    # Budget accounting is incremental: each value is measured once, and only the value being
    # fitted is walked. Measuring the whole block per row would cost seconds on a real database
    # because the dossier carries ~90k characters before projection.
    overhead = _size(head) + _size(
        {"missing": missing, "limitations": limitations, "evidence_ids": evidence_ids}
    )
    remaining = budget - overhead - _MARKER_RESERVE

    for key in ordered:
        value = facts[key]
        size = _size(value)
        if size <= remaining:
            kept[key] = value
            remaining -= size
            continue
        cut_value, used, cut = _fit(value, remaining)
        if cut_value is None:
            dropped.append(key)
            continue
        kept[key] = cut_value
        remaining -= used
        omitted[key] = cut

    while _size(_block()) > budget:
        shrinkable = next(
            (
                name
                for name in reversed(ordered)
                if name in kept and isinstance(kept[name], (list, dict)) and kept[name]
            ),
            None,
        )
        if shrinkable is None:
            break
        _shrink(shrinkable)
    return _block()

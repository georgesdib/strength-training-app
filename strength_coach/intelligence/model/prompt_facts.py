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
MAX_EVIDENCE_IDS = 12

#: Headline aggregates first, row-level detail last. Order is the compaction order: a key that
#: does not fit is dropped, and the tail of an array is omitted before the array itself is.
FACT_PRIORITY: dict[str, tuple[str, ...]] = {
    "get_weekly_review": (
        "activity",
        "volume",
        "adherence",
        "sessions",
        "readiness",
        "progression",
        "programme",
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
    "get_longevity_assessment": ("last_week", "current_week", "vo2max"),
}


def _size(value: object) -> int:
    """Serialised length of one value, the same measure the dossier cap uses."""
    return len(json.dumps(value, default=str, ensure_ascii=False))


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

    def _shrink(key: str) -> None:
        """Shorten one value by its last row or entry, keeping the produced order."""
        value = kept.get(key)
        if isinstance(value, list) and value:
            kept[key] = value[:-1]
        elif isinstance(value, dict) and value:
            kept[key] = dict(list(value.items())[:-1])
        else:
            return
        omitted[key] = omitted.get(key, 0) + 1
        if not kept[key]:
            kept.pop(key, None)
            omitted.pop(key, None)
            if key not in dropped:
                dropped.append(key)

    # Greedy in priority order, measuring the whole block each time: a list or a mapping is
    # shortened until it fits, and only a value that cannot fit at all is dropped. The final
    # trim keeps the budget exact after the marker is added, because the marker costs
    # characters of its own and grows as keys are cut.
    for key in ordered:
        kept[key] = facts[key]
        while _size(_block()) > budget:
            if key in kept and isinstance(kept[key], (list, dict)) and kept[key]:
                _shrink(key)
                continue
            kept.pop(key, None)
            omitted.pop(key, None)
            if key not in dropped:
                dropped.append(key)
            break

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

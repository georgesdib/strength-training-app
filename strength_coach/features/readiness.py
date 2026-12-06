"""Readiness configuration: how the daily input is derived and what moves a load.

The mechanical pipeline — sentinel mapping, numeric coercion, the duplicate-row merge — lives in
`ingest.readiness` and is documented in `docs/READINESS.md`. This module holds the parts a user
may want to change: which fields the fatigue modifier reads, at what threshold, and which merge
strategy is in force.

Only the implemented strategies are accepted. A config value that silently did nothing would be
worse than an error, because the athlete would believe they had changed the behaviour.
"""

from __future__ import annotations

import datetime
import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

from strength_coach.store import queries, repositories
from strength_coach.utils import paths
from strength_coach.utils import readiness as readiness_utils

KNOWN_FIELDS = readiness_utils.READINESS_FIELDS
MERGE_STRATEGIES = ("most_complete",)
TIE_BREAKS = ("latest",)


class ReadinessConfigError(ValueError):
    """The readiness configuration is invalid or asks for something unimplemented."""


@dataclass(frozen=True)
class ReadinessConfig:
    """Validated readiness inputs, component settings, and scoring configuration."""

    modifier_fields: tuple[str, ...] = ("sleep", "energy")
    at_or_below: float = 2.0
    merge_strategy: str = "most_complete"
    tie_break: str = "latest"
    set_reduction_enabled: bool = True
    set_reduction_score_below: float = 0.50
    set_reduction_sets: int = 1
    set_reduction_include_essential: bool = True
    source_path: Path = Path()

    def trigger(self, readiness: Mapping[str, Any] | None) -> str | None:
        """Which configured field, if any, crosses the fatigue threshold.

        Higher is better on every readiness scale, so a value *at or below* the threshold is
        the risk side. A missing value never triggers, and never counts as fine either — the
        caller reports that the modifier was not applied.
        """
        if not readiness:
            return None
        for field in self.modifier_fields:
            value = readiness.get(field)
            if value is None:
                continue
            try:
                if float(value) <= self.at_or_below:
                    return f"{field}={value:g}"
            except (TypeError, ValueError):
                continue
        return None

    @classmethod
    @lru_cache(maxsize=8)
    def load(cls, path: str | Path | None = None) -> ReadinessConfig:
        source = Path(path or paths.readiness_yaml())
        if not source.exists():
            return cls(source_path=source)
        raw = yaml.safe_load(source.read_text(encoding="utf-8")) or {}

        merge = raw.get("merge") or {}
        strategy = str(merge.get("strategy", "most_complete"))
        tie_break = str(merge.get("tie_break", "latest"))
        if strategy not in MERGE_STRATEGIES:
            raise ReadinessConfigError(
                f"merge.strategy {strategy!r} is not implemented; known: {MERGE_STRATEGIES}"
            )
        if tie_break not in TIE_BREAKS:
            raise ReadinessConfigError(
                f"merge.tie_break {tie_break!r} is not implemented; known: {TIE_BREAKS}"
            )

        modifier = raw.get("modifier") or {}
        fields = tuple(str(f) for f in (modifier.get("fields") or ("sleep", "energy")))
        unknown = [f for f in fields if f not in KNOWN_FIELDS]
        if unknown:
            raise ReadinessConfigError(f"modifier.fields: unknown readiness fields {unknown}")

        set_reduction = raw.get("set_reduction") or {}
        return cls(
            modifier_fields=fields,
            at_or_below=float(modifier.get("at_or_below", 2)),
            merge_strategy=strategy,
            tie_break=tie_break,
            set_reduction_enabled=bool(set_reduction.get("enabled", True)),
            set_reduction_score_below=float(set_reduction.get("score_below", 0.50)),
            set_reduction_sets=max(0, int(set_reduction.get("sets", 1))),
            set_reduction_include_essential=bool(
                set_reduction.get("include_essential", True)
            ),
            source_path=source,
        )


def save_set_reduction(
    *,
    enabled: bool,
    score_below: float,
    sets: int,
    include_essential: bool,
    path: str | Path | None = None,
) -> ReadinessConfig:
    """Write the volume-valve block without rewriting the rest of readiness config."""
    if not 0.0 <= float(score_below) <= 1.0:
        raise ValueError("set_reduction.score_below must be 0.00-1.00")
    if int(sets) < 0:
        raise ValueError("set_reduction.sets must be >= 0")
    source = Path(path or paths.readiness_yaml())
    text = source.read_text(encoding="utf-8")
    block = (
        "set_reduction:\n"
        "  # Poor readiness reduces load/RIR; this optional valve removes accessory sets.\n"
        f"  enabled: {'true' if enabled else 'false'}\n"
        f"  score_below: {float(score_below):.2f}\n"
        f"  sets: {int(sets)}\n"
        f"  include_essential: {'true' if include_essential else 'false'}\n"
    )
    pattern = re.compile(r"^set_reduction:\n(?:[ \t].*\n)*", re.MULTILINE)
    text = pattern.sub(block, text, count=1) if pattern.search(text) else text.rstrip() + "\n\n" + block
    fd, tmp = tempfile.mkstemp(prefix=source.name + ".", dir=str(source.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, source)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return ReadinessConfig.load(source)


def as_dict(config: ReadinessConfig) -> dict[str, Any]:
    return {
        "modifier_fields": list(config.modifier_fields),
        "at_or_below": config.at_or_below,
        "merge_strategy": config.merge_strategy,
        "tie_break": config.tie_break,
        "set_reduction_enabled": config.set_reduction_enabled,
        "set_reduction_score_below": config.set_reduction_score_below,
        "set_reduction_sets": config.set_reduction_sets,
        "set_reduction_include_essential": config.set_reduction_include_essential,
    }


def record_manual(conn, on_date: str, values: Mapping[str, float],
                  note: str | None = None) -> int:
    """Validate the whole reading, then append one entry per provided field.

    Shared by the CLI and the web UI so both obey the same precedence and validation. A
    half-written day would be worse than a rejected one, so every value is checked first.
    """
    try:
        datetime.date.fromisoformat(on_date)
    except ValueError as exc:
        raise ValueError(f"date must be YYYY-MM-DD: {on_date}") from exc
    if not values:
        raise ValueError("give at least one readiness field")
    specs = queries.readiness_input_specs(conn, on_date)
    for field, value in values.items():
        if field in readiness_utils.LEGACY_FIELDS:
            raise ValueError(f"{field} is a legacy calibration label, not a readiness input")
        readiness_utils.validate_input(field, value, specs.get(field))
    # A multi-field save must be all-or-nothing: a constraint error halfway through would
    # leave a partial readiness day that looks like a complete reading.
    started = not conn.in_transaction
    if started:
        conn.execute("BEGIN IMMEDIATE")
    try:
        for field in sorted(values):
            repositories.append_readiness_entry(
                conn, on_date=on_date, field=field, value=float(values[field]), note=note,
            )
    except Exception:
        if started:
            conn.execute("ROLLBACK")
        raise
    if started:
        conn.execute("COMMIT")
    return len(values)


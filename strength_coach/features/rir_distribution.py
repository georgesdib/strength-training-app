"""Descriptive per-lift RIR distribution over working sets.

The display answers a data-quality and training-habit question: how often is each lift taken
to each effort level, and how many sets would qualify for the advisory recovery guard. It is
descriptive only and never feeds a prescription, threshold or training decision.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from dataclasses import dataclass
from typing import Any

import pandas as pd

from strength_coach.features import derived
from strength_coach.features import recovery_guard as recovery_guard_feature
from strength_coach.store import queries
from strength_coach.utils import exercises

RIR_BUCKETS = ("0", "1", "2", "3", "4", "5_plus", "missing")


@dataclass(frozen=True)
class RirDistributionRow:
    """One lift's working-set effort distribution in the selected window."""

    exercise_id: str
    display: str
    main_lift: bool
    primary_compound: bool
    total: int
    counts: dict[str, int]
    percent: dict[str, float]
    median_rir: float | None
    guard_eligible: int

    def as_dict(self) -> dict[str, Any]:
        """Plain-data form for the web/CLI payload."""
        return {
            "exercise_id": self.exercise_id,
            "display": self.display,
            "main_lift": self.main_lift,
            "primary_compound": self.primary_compound,
            "total": self.total,
            "counts": dict(self.counts),
            "percent": {key: round(value, 1) for key, value in self.percent.items()},
            "median_rir": None if self.median_rir is None else round(self.median_rir, 2),
            "guard_eligible": self.guard_eligible,
        }


def _bucket(value: Any) -> str:
    try:
        if value is None or pd.isna(value):
            return "missing"
    except (TypeError, ValueError):
        return "missing"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "missing"
    if number >= 5:
        return "5_plus"
    bucket = int(number)
    return str(bucket) if 0 <= bucket <= 4 else "missing"


def compute(
    conn, on_date: str, *, window_days: int = 84,
    guard_config: recovery_guard_feature.RecoveryGuardConfig | None = None,
) -> list[RirDistributionRow]:
    """Compute one row per exercise with at least one working set in the window."""
    if not 7 <= int(window_days) <= 365:
        raise ValueError("window_days must be between 7 and 365")
    cfg = guard_config if guard_config is not None else recovery_guard_feature.RecoveryGuardConfig.load()
    end = dt.date.fromisoformat(str(on_date))
    start = end - dt.timedelta(days=int(window_days))
    raw = queries.clean_sets(conn, start=start.isoformat(), end=end.isoformat())
    if raw.empty:
        return []
    entities = exercises.taxonomy().entities
    frame = raw[raw["is_working_set"].astype(bool)].copy()
    if frame.empty:
        return []
    frame = derived.enrich(frame, entities)
    rows: list[RirDistributionRow] = []
    for exercise_id, group in frame.groupby("exercise_id", sort=False):
        entity = entities.get(str(exercise_id), {})
        counts = Counter(_bucket(value) for value in group["rir"].tolist())
        total = int(len(group))
        numeric = pd.to_numeric(group["rir"], errors="coerce").dropna()
        median = float(numeric.median()) if not numeric.empty else None
        qualifying = cfg.qualifying
        guard = int(
            (
                bool(entity.get("primary_compound"))
                & pd.to_numeric(group["rir"], errors="coerce").eq(qualifying.rir)
                & pd.to_numeric(group["reps"], errors="coerce").between(
                    qualifying.min_reps, qualifying.max_reps,
                )
                & group["e1rm_kg"].notna()
            ).sum()
        )
        rows.append(RirDistributionRow(
            exercise_id=str(exercise_id),
            display=str(entity.get("display") or exercise_id),
            main_lift=bool(entity.get("main_lift")),
            primary_compound=bool(entity.get("primary_compound")),
            total=total,
            counts={key: int(counts.get(key, 0)) for key in RIR_BUCKETS},
            percent={key: (counts.get(key, 0) / total * 100.0 if total else 0.0)
                     for key in RIR_BUCKETS},
            median_rir=median,
            guard_eligible=guard,
        ))
    rows.sort(key=lambda row: (not row.main_lift, not row.primary_compound, row.exercise_id))
    return rows


def report(
    conn, on_date: str, *, window_days: int = 84,
    guard_config: recovery_guard_feature.RecoveryGuardConfig | None = None,
) -> dict[str, Any]:
    """API/CLI payload for the RIR distribution table."""
    cfg = guard_config if guard_config is not None else recovery_guard_feature.RecoveryGuardConfig.load()
    end = dt.date.fromisoformat(str(on_date))
    start = end - dt.timedelta(days=int(window_days))
    return {
        "as_of": end.isoformat(),
        "from": start.isoformat(),
        "window_days": int(window_days),
        "rows": [row.as_dict() for row in compute(
            conn, on_date, window_days=window_days, guard_config=cfg,
        )],
    }

"""Rolling hard-set exposure: a descriptive acute-vs-chronic ratio.

This is the arithmetic family of ACWR, which the project already rejected as an injury-risk
rule (DEC-ACWR-01). It is therefore kept descriptive: it counts hard sets, compares the last
seven days with the preceding four weeks, abstains whenever the data cannot support the
comparison, and never changes a prescription unless the athlete explicitly enables the
accessory trim (DEC-EXPOSURE-02, docs/technical/features/FATIGUE-SIGNALS.md).

Definitions:
* hard set = a working set with RIR <= effort_max_rir;
* the chronic window is the 28 days immediately before the acute window (non-overlapping);
* a missing RIR is unknown, never easy and never hard: it lowers coverage instead.
"""

from __future__ import annotations

import datetime as dt
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from strength_coach.features import breaks as breaks_feature
from strength_coach.features import volume as volume_feature
from strength_coach.store import queries
from strength_coach.utils import config_io, exercises

SIGNALS = ("high", "normal", "low", "unknown")
ABSTAIN_REASONS = (
    "break_in_window",
    "deload_in_window",
    "insufficient_sessions",
    "low_coverage",
    "zero_baseline",
    "gap_in_window",
)


@dataclass(frozen=True)
class ExposureConfig:
    """Configuration for grouping and evaluating recent training exposures."""

    acute_days: int = 7
    chronic_days: int = 28
    effort_max_rir: int = 4
    min_sessions: int = 8
    min_coverage: float = 0.80
    high_ratio: float = 1.3
    low_ratio: float = 0.7
    gap_days: int = 10
    #: YAML `trim.*` guardrails (issue #96 PR B): required, no code
    #: default; a missing key fails fast on both paths.
    trim_max_sets_per_session: int = field(kw_only=True)
    trim_max_sets_per_item: int = field(kw_only=True)
    trim_floor_sets: int = field(kw_only=True)
    source_path: Path = Path()

    @classmethod
    def from_document(
        cls, raw: Mapping[str, Any] | None, *, source: Path | None = None,
    ) -> ExposureConfig:
        """Build from an already-parsed document.

        The core-boundary path uses this: the document is part of the input, so the engine never
        reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        raw = raw or {}
        trim = raw.get("trim") or {}
        for key in ("max_sets_per_session", "max_sets_per_item", "floor_sets"):
            if key not in trim or trim[key] is None:
                raise ValueError(
                    f"exposure config missing required key: trim.{key}"
                )
        return cls(
            acute_days=int(raw.get("acute_days", 7)),
            chronic_days=int(raw.get("chronic_days", 28)),
            effort_max_rir=int(raw.get("effort_max_rir", 4)),
            min_sessions=int(raw.get("min_sessions", 8)),
            min_coverage=float(raw.get("min_coverage", 0.80)),
            high_ratio=float(raw.get("high_ratio", 1.3)),
            low_ratio=float(raw.get("low_ratio", 0.7)),
            gap_days=int(raw.get("gap_days", 10)),
            trim_max_sets_per_session=int(trim["max_sets_per_session"]),
            trim_max_sets_per_item=int(trim["max_sets_per_item"]),
            trim_floor_sets=int(trim["floor_sets"]),
            source_path=source or Path(),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> ExposureConfig:
        raw, source = config_io.load_optional_yaml("exposure", path)
        return cls.from_document(raw, source=source)


@dataclass(frozen=True)
class GroupExposure:
    """Exposure totals and timing for one exercise or movement group."""

    group: str
    acute_hard_sets: int
    chronic_hard_sets: int
    baseline: float
    ratio: float | None
    signal: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "group": self.group,
            "acute_hard_sets": self.acute_hard_sets,
            "chronic_hard_sets": self.chronic_hard_sets,
            "baseline": round(self.baseline, 2),
            "ratio": None if self.ratio is None else round(self.ratio, 2),
            "signal": self.signal,
        }


@dataclass(frozen=True)
class ExposureReport:
    """Complete exposure summary for a requested athlete and date range."""

    on_date: str
    acute_start: str
    acute_end: str
    chronic_start: str
    chronic_end: str
    acute_hard_sets: int
    chronic_hard_sets: int
    baseline: float
    ratio: float | None
    previous_ratio: float | None
    coverage: float
    sessions: int
    signal: str
    abstain: tuple[str, ...]
    flags: dict[str, Any]
    groups: tuple[GroupExposure, ...]
    advisories: tuple[str, ...]

    @property
    def active(self) -> bool:
        return self.signal in {"high", "low"}

    def as_dict(self) -> dict[str, Any]:
        return {
            "on_date": self.on_date,
            "windows": {
                "acute": {"start": self.acute_start, "end": self.acute_end},
                "chronic": {"start": self.chronic_start, "end": self.chronic_end},
            },
            "acute_hard_sets": self.acute_hard_sets,
            "chronic_hard_sets": self.chronic_hard_sets,
            "baseline": round(self.baseline, 2),
            "ratio": None if self.ratio is None else round(self.ratio, 2),
            "previous_ratio": (
                None if self.previous_ratio is None else round(self.previous_ratio, 2)
            ),
            "coverage": round(self.coverage, 3),
            "sessions": self.sessions,
            "signal": self.signal,
            "active": self.active,
            "abstain": list(self.abstain),
            "flags": dict(self.flags),
            "groups": [group.as_dict() for group in self.groups],
            "advisories": list(self.advisories),
        }


def _window(day: dt.date, config: ExposureConfig) -> tuple[dt.date, dt.date, dt.date, dt.date]:
    acute_end = day
    acute_start = day - dt.timedelta(days=config.acute_days - 1)
    chronic_end = acute_start - dt.timedelta(days=1)
    chronic_start = chronic_end - dt.timedelta(days=config.chronic_days - 1)
    return acute_start, acute_end, chronic_start, chronic_end


def _dates(frame: pd.DataFrame) -> pd.Series:
    return pd.to_datetime(frame["date"]).dt.date


def hard_set_mask(frame: pd.DataFrame, config: ExposureConfig) -> pd.Series:
    """Boolean hard-set mask shared by exposure and monitoring.

    A hard set is a working set with a known RIR at or below the configured effort ceiling.
    Missing RIR is unknown, not easy and not hard. Warm-ups are not working sets.
    """
    if frame.empty:
        return pd.Series(False, index=frame.index, dtype=bool)
    working = (
        frame["is_working_set"].fillna(False).astype(bool)
        if "is_working_set" in frame.columns
        else pd.Series(True, index=frame.index, dtype=bool)
    )
    rir = pd.to_numeric(frame["rir"], errors="coerce") if "rir" in frame.columns else pd.Series(
        float("nan"), index=frame.index
    )
    return working & rir.notna() & (rir <= config.effort_max_rir)


def is_hard_set(set_row: Mapping[str, Any], config: ExposureConfig) -> bool:
    """Scalar form of hard_set_mask for one already-selected set."""
    if not bool(set_row.get("is_working_set", True)):
        return False
    try:
        rir_raw = set_row.get("rir")
        if rir_raw is None:
            return False
        rir = float(rir_raw)
    except (TypeError, ValueError):
        return False
    return rir == rir and rir <= config.effort_max_rir


def _hard(frame: pd.DataFrame, config: ExposureConfig) -> pd.DataFrame:
    return frame[hard_set_mask(frame, config)]


def _count(frame: pd.DataFrame, start: dt.date, end: dt.date,
           config: ExposureConfig) -> int:
    if frame.empty:
        return 0
    hard = _hard(frame, config)
    if hard.empty:
        return 0
    dates = _dates(hard)
    return int(((dates >= start) & (dates <= end)).sum())


def _sessions_in(frame: pd.DataFrame, start: dt.date, end: dt.date) -> int:
    if frame.empty:
        return 0
    dates = _dates(frame)
    inside = frame[(dates >= start) & (dates <= end)]
    return int(inside["session_id"].nunique())


def _coverage_in(frame: pd.DataFrame, start: dt.date, end: dt.date) -> float:
    if frame.empty:
        return 0.0
    dates = _dates(frame)
    inside = frame[(dates >= start) & (dates <= end)]
    if inside.empty:
        return 0.0
    return float(inside["rir"].notna().mean())


def _ratio(acute_hard: int, chronic_hard: int, config: ExposureConfig) -> float | None:
    weeks = config.chronic_days / 7.0
    if chronic_hard <= 0 or weeks <= 0:
        return None
    return acute_hard / (chronic_hard / weeks)


def _gap_days(frame: pd.DataFrame, start: dt.date, end: dt.date) -> int:
    if frame.empty:
        return 0
    dates = sorted({value for value in _dates(frame) if start <= value <= end})
    points = [start, *dates, end]
    return max((b - a).days for a, b in zip(points, points[1:], strict=False))


def _group_for(
    exercise_id: str, entities: Mapping[str, Mapping[str, Any]],
    volume_keys: Mapping[str, str] | None = None,
) -> str:
    pattern = str(entities.get(str(exercise_id), {}).get("pattern") or "")
    return (
        volume_feature.volume_target_key(pattern, keys=volume_keys)
        if pattern else "unknown"
    )


def compute(
    conn, on_date: str, config: ExposureConfig | None = None,
    *, volume_keys: Mapping[str, str] | None = None,
) -> ExposureReport:
    """The rolling exposure report for one date. Read-only; writes nothing.

    `volume_keys` is the gathered pattern -> volume-key mapping; omit it only on adapter
    calls that may read the shipped registry.
    """
    cfg = config if config is not None else ExposureConfig.load()
    day = dt.date.fromisoformat(str(on_date)[:10])
    acute_start, acute_end, chronic_start, chronic_end = _window(day, cfg)
    prev_start, prev_end, prev_chronic_start, prev_chronic_end = _window(
        day - dt.timedelta(days=7), cfg
    )

    # Load back to the earlier chronic window as well: the previous-week ratio compares
    # against its own four-week baseline, which starts a week before this one.
    load_start = min(chronic_start, prev_chronic_start)
    frame = queries.clean_sets(
        conn, start=load_start.isoformat(), end=acute_end.isoformat()
    )
    if not frame.empty:
        frame = frame[frame["is_working_set"]].copy()

    # The day of each hard set, read once: the totals and every group count from it.
    hard = _hard(frame, cfg)
    hard_days = _dates(hard) if not hard.empty else pd.Series(dtype=object)
    acute_days = (hard_days >= acute_start) & (hard_days <= acute_end)
    chronic_days = (hard_days >= chronic_start) & (hard_days <= chronic_end)
    acute_hard = int(acute_days.sum())
    chronic_hard = int(chronic_days.sum())
    sessions = _sessions_in(frame, chronic_start, chronic_end)
    coverage = _coverage_in(frame, chronic_start, chronic_end)

    ratio = _ratio(acute_hard, chronic_hard, cfg)
    baseline = chronic_hard / (cfg.chronic_days / 7.0) if chronic_hard else 0.0

    abstain: list[str] = []
    if any(
        not item.cancelled
        and item.starts_on <= acute_end.isoformat()
        and item.ends_on >= chronic_start.isoformat()
        for item in breaks_feature.all_breaks(conn)
    ):
        abstain.append("break_in_window")
    deload_rows = conn.execute(
        "SELECT COUNT(*) FROM prescription_modifier WHERE modifier_key = 'MOD-DELOAD-001' "
        "AND applied_on BETWEEN ? AND ?",
        (chronic_start.isoformat(), acute_end.isoformat()),
    ).fetchone()[0]
    if int(deload_rows) > 0:
        abstain.append("deload_in_window")
    if sessions < cfg.min_sessions:
        abstain.append("insufficient_sessions")
    if coverage < cfg.min_coverage:
        abstain.append("low_coverage")
    if chronic_hard <= 0:
        abstain.append("zero_baseline")
    gap = _gap_days(frame, chronic_start, chronic_end)
    if gap > cfg.gap_days:
        abstain.append("gap_in_window")

    signal = "unknown"
    if not abstain and ratio is not None:
        if ratio >= cfg.high_ratio:
            signal = "high"
        elif ratio <= cfg.low_ratio:
            signal = "low"
        else:
            signal = "normal"

    # The previous week's ratio supports the two-week low-exposure advisory. It is advisory,
    # so its own coverage is not re-gated.
    previous_ratio = _ratio(
        _count(frame, prev_start, prev_end, cfg),
        _count(frame, prev_chronic_start, prev_chronic_end, cfg),
        cfg,
    )

    entities = exercises.taxonomy().entities
    groups: list[GroupExposure] = []
    if not frame.empty:
        group_of = {
            value: _group_for(value, entities, volume_keys)
            for value in frame["exercise_id"].unique()
        }
        acute_by_group = Counter(group_of[value] for value in hard["exercise_id"][acute_days])
        chronic_by_group = Counter(
            group_of[value] for value in hard["exercise_id"][chronic_days]
        )
        for group in sorted(set(group_of.values())):
            acute_group = acute_by_group[group]
            chronic_group = chronic_by_group[group]
            group_ratio = _ratio(acute_group, chronic_group, cfg)
            if group_ratio is None:
                group_signal = "unknown"
            elif group_ratio >= cfg.high_ratio:
                group_signal = "high"
            elif group_ratio <= cfg.low_ratio:
                group_signal = "low"
            else:
                group_signal = "normal"
            groups.append(GroupExposure(
                str(group), acute_group, chronic_group,
                chronic_group / (cfg.chronic_days / 7.0) if chronic_group else 0.0,
                group_ratio, group_signal,
            ))

    advisories: list[str] = []
    if signal == "low" and previous_ratio is not None and previous_ratio <= cfg.low_ratio:
        advisories.append(
            "low exposure: the last two weeks are at or below "
            f"{cfg.low_ratio:g} of the preceding four-week average. This may reflect missed "
            "sessions, a deload or intentional rest; low exposure alone is not evidence of "
            "under-stimulation"
        )

    return ExposureReport(
        on_date=day.isoformat(),
        acute_start=acute_start.isoformat(),
        acute_end=acute_end.isoformat(),
        chronic_start=chronic_start.isoformat(),
        chronic_end=chronic_end.isoformat(),
        acute_hard_sets=acute_hard,
        chronic_hard_sets=chronic_hard,
        baseline=baseline,
        ratio=ratio,
        previous_ratio=previous_ratio,
        coverage=coverage,
        sessions=sessions,
        signal=signal,
        abstain=tuple(abstain),
        flags={
            "gap_days": gap,
            "effort_max_rir": cfg.effort_max_rir,
            "high_ratio": cfg.high_ratio,
            "low_ratio": cfg.low_ratio,
            "min_sessions": cfg.min_sessions,
            "min_coverage": cfg.min_coverage,
        },
        groups=tuple(groups),
        advisories=tuple(advisories),
    )

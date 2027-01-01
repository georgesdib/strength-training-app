"""Calibrate return-to-training retention from the athlete's own gaps.

The fixed continuity bands are the default. This module only proposes a band-specific load
factor when there are enough observed returns and the bootstrap interval is tight; otherwise
the engine keeps the fixed rule. It is a descriptive retention estimate, not a fatigue model.

A "return" is the first session for one lift after a gap of at least `short_days`. The ratio is
the first return session's best working e1RM divided by the last pre-gap session's best working
e1RM. That normalises reps/RIR as far as the e1RM formula allows, while still comparing the
same lift.

Ownership (issues #145/#153): flag-on, the core fits this calibration
from raw history rows (prescription path) and through the narrow
`--continuity-only` contract (read-only surfaces); this Python fit
serves only the flag-off engine and the retrospective diagnostic,
which re-fits walk-forward prefixes under a reduced bootstrap and
never changes a prescription. It must not run on a flag-on build.
"""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pandas as pd

from strength_coach.utils import config_io

NOTE = (
    "Fixed continuity remains the fallback; a calibrated factor is used only when "
    "the band has enough returns and a tight bootstrap interval."
)


@dataclass(frozen=True)
class CalibrationConfig:
    """Observation-window and fit settings for continuity calibration."""

    enabled: bool = True
    apply: bool = True
    min_returns_per_band: int = 5
    min_total_returns: int = 12
    max_gap_days: int = 365
    min_ratio: float = 0.50
    max_ratio: float = 1.50
    bootstrap_samples: int = 1000
    confidence: float = 0.95
    max_ci_width: float = 0.15
    factor_floor: float = 0.85
    allow_relax_fixed: bool = False
    seed: int = 20261020
    source_path: Path = Path()

    @classmethod
    def from_document(
        cls, raw: Mapping[str, Any] | None, *, source: Path | None = None,
    ) -> CalibrationConfig:
        """Build from an already-parsed document.

        The core-boundary path uses this: the document is part of the input, so the engine never
        reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        # YAML is authoritative and fail-fast (schema v14): a
        # missing key is malformed configuration, never a code
        # default the athlete did not choose — the same rule the
        # thresholds/session-fit documents already follow. The
        # dataclass defaults exist for direct construction in
        # tests, not as a fallback for a partial document.
        raw = raw or {}
        def req(key: str) -> Any:
            if key not in raw or raw[key] is None:
                raise ValueError(
                    f"continuity-calibration config missing required key: {key}"
                )
            return raw[key]
        return cls(
            enabled=bool(req("enabled")),
            apply=bool(req("apply")),
            min_returns_per_band=int(req("min_returns_per_band")),
            min_total_returns=int(req("min_total_returns")),
            max_gap_days=int(req("max_gap_days")),
            min_ratio=float(req("min_ratio")),
            max_ratio=float(req("max_ratio")),
            bootstrap_samples=int(req("bootstrap_samples")),
            confidence=float(req("confidence")),
            max_ci_width=float(req("max_ci_width")),
            factor_floor=float(req("factor_floor")),
            allow_relax_fixed=bool(req("allow_relax_fixed")),
            seed=int(req("seed")),
            source_path=source or Path(),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> CalibrationConfig:
        raw, source = config_io.load_yaml("continuity_calibration", path)
        return cls.from_document(raw, source=source)


def save_allow_relax_fixed(value: bool, path: str | Path | None = None) -> CalibrationConfig:
    """Toggle whether a well-observed band may relax the fixed reduction.

    Line-based update keeps the explanatory comments in the checked-in config.
    """
    source = config_io.document_path("continuity_calibration") if path is None else Path(path)
    text, _source = config_io.read_text("continuity_calibration", source)
    replacement = f"allow_relax_fixed: {'true' if value else 'false'}"
    pattern = re.compile(r"^allow_relax_fixed:\s*(?:true|false)\s*(?:#.*)?$", re.MULTILINE)
    if pattern.search(text):
        text = pattern.sub(replacement, text, count=1)
    else:
        text = text.rstrip() + "\n" + replacement + "\n"
    fd, tmp = tempfile.mkstemp(prefix=source.name + ".", dir=str(source.parent), text=True)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, source)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return CalibrationConfig.load(source)


@dataclass(frozen=True)
class BandEstimate:
    """Estimated calibration values and uncertainty for one continuity band."""

    band: str
    n: int
    median: float | None
    low: float | None
    high: float | None
    fixed: float
    factor: float
    status: str
    applied: bool
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "band": self.band,
            "n": self.n,
            "median": None if self.median is None else round(self.median, 4),
            "ci_low": None if self.low is None else round(self.low, 4),
            "ci_high": None if self.high is None else round(self.high, 4),
            "fixed": self.fixed,
            "factor": self.factor,
            "status": self.status,
            "applied": self.applied,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Calibration:
    """Continuity calibration results and evidence for the configured bands."""

    bands: Mapping[str, BandEstimate]
    n_total: int
    applied: bool
    note: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "n_total": self.n_total,
            "applied": self.applied,
            "note": self.note,
            "bands": {key: value.as_dict() for key, value in self.bands.items()},
        }


def _band(days: int, short_days: int, medium_days: int, long_days: int) -> str | None:
    if days < short_days:
        return None
    if days >= long_days:
        return "long"
    if days >= medium_days:
        return "medium"
    return "short"


def _fixed(band: str, medium_multiplier: float, long_multiplier: float) -> float:
    return {"short": 1.0, "medium": medium_multiplier, "long": long_multiplier}[band]


def _sessions(sets: pd.DataFrame) -> pd.DataFrame:
    if sets.empty or not {"date", "exercise_id", "e1rm_kg"}.issubset(sets.columns):
        return pd.DataFrame(columns=["date", "exercise_id", "e1rm_kg"])
    frame = sets
    if "is_working_set" in frame.columns:
        frame = frame[frame["is_working_set"].astype(bool)]
    frame = frame[["date", "exercise_id", "e1rm_kg"]].dropna()
    if frame.empty:
        return pd.DataFrame(columns=["date", "exercise_id", "e1rm_kg"])
    # One observation per lift/day: the best working-set e1RM that day.
    grouped = frame.groupby(["exercise_id", "date"], as_index=False)["e1rm_kg"].max()
    return cast(pd.DataFrame, grouped).sort_values(["exercise_id", "date"])


def _returns(
    sessions: pd.DataFrame,
    *,
    short_days: int,
    medium_days: int,
    long_days: int,
    cfg: CalibrationConfig,
) -> dict[str, list[float]]:
    out: dict[str, list[float]] = {"short": [], "medium": [], "long": []}
    for _exercise_id, group in sessions.groupby("exercise_id", sort=False):
        rows = list(group.itertuples(index=False))
        for previous, current in zip(rows, rows[1:], strict=False):
            gap = int(
                (pd.Timestamp(cast(Any, current.date))
                 - pd.Timestamp(cast(Any, previous.date))).days
            )
            if gap < short_days or gap > cfg.max_gap_days:
                continue
            band = _band(gap, short_days, medium_days, long_days)
            if band is None:
                continue
            before = float(cast(Any, previous.e1rm_kg))
            after = float(cast(Any, current.e1rm_kg))
            if before <= 0:
                continue
            ratio = after / before
            if cfg.min_ratio <= ratio <= cfg.max_ratio:
                out[band].append(ratio)
    return out


class _SplitMix64:
    """Deterministic bootstrap draws (issue #98 PR 3).

    One named generator, seeded from the YAML `seed`, so the fit is
    reproducible from the supplied policy alone on every path that
    derives it. Index selection is modulo the band size; the slight
    modulo bias is immaterial at bootstrap sample sizes and is part
    of the stated method, not a hidden choice.
    """

    _MASK = (1 << 64) - 1

    def __init__(self, seed: int) -> None:
        self._state = int(seed) & self._MASK

    def next_index(self, n: int) -> int:
        self._state = (self._state + 0x9E3779B97F4A7C15) & self._MASK
        z = self._state
        z = ((z ^ (z >> 30)) * 0xBF58476D1CE4E5B9) & self._MASK
        z = ((z ^ (z >> 27)) * 0x94D049BB133111EB) & self._MASK
        return (z ^ (z >> 31)) % n


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _quantile(ordered: list[float], q: float) -> float:
    """Linear-interpolation quantile over pre-sorted values."""
    if len(ordered) == 1:
        return ordered[0]
    pos = q * (len(ordered) - 1)
    low = int(pos)
    frac = pos - low
    if low + 1 >= len(ordered):
        return ordered[-1]
    return ordered[low] + frac * (ordered[low + 1] - ordered[low])


def compute(
    sets: pd.DataFrame,
    *,
    short_days: int,
    medium_days: int,
    long_days: int,
    medium_multiplier: float,
    long_multiplier: float,
    config: CalibrationConfig | None = None,
) -> Calibration:
    """Fit band retention; return fixed factors whenever a band is under-powered."""
    cfg = config if config is not None else CalibrationConfig.load()
    returns = _returns(
        _sessions(sets), short_days=short_days, medium_days=medium_days,
        long_days=long_days, cfg=cfg,
    )
    n_total = sum(len(values) for values in returns.values())
    rng = _SplitMix64(cfg.seed)
    bands: dict[str, BandEstimate] = {}
    for band in ("short", "medium", "long"):
        fixed = _fixed(band, medium_multiplier, long_multiplier)
        values = [float(v) for v in returns[band]]
        n = len(values)
        median = _median(values) if n else None
        low = high = None
        if n and cfg.bootstrap_samples > 0:
            estimates = sorted(
                _median([values[rng.next_index(n)] for _ in range(n)])
                for _ in range(cfg.bootstrap_samples)
            )
            alpha = (1.0 - cfg.confidence) / 2.0
            low = _quantile(estimates, alpha)
            high = _quantile(estimates, 1.0 - alpha)
        status = "ok"
        reason = ""
        if n < cfg.min_returns_per_band or n_total < cfg.min_total_returns:
            status = "insufficient"
            reason = (
                f"{n} return(s) in this band, {n_total} total; "
                f"need {cfg.min_returns_per_band}/{cfg.min_total_returns}; fixed rule kept"
            )
        elif low is None or high is None or (high - low) > cfg.max_ci_width:
            status = "uncertain"
            reason = "bootstrap interval is too wide; fixed rule kept"
        elif not cfg.enabled:
            status = "disabled"
            reason = "calibration disabled; fixed rule kept"
        elif not cfg.apply:
            status = "report_only"
            reason = "calibration report only; fixed rule kept"

        factor = fixed
        applied = False
        if status == "ok":
            assert median is not None and low is not None and high is not None
            candidate = min(fixed, median) if not cfg.allow_relax_fixed else median
            factor = max(cfg.factor_floor, min(1.0, float(candidate)))
            if not cfg.allow_relax_fixed and median > fixed:
                factor = fixed
                reason = "model suggests less reduction than the fixed rule; fixed rule kept"
            elif abs(factor - fixed) < 1e-9:
                reason = "calibrated factor equals the fixed rule"
            else:
                reason = f"calibrated from {n} return(s); CI {low:.3f}-{high:.3f}"
                applied = True
        bands[band] = BandEstimate(
            band=band, n=n, median=median, low=low, high=high,
            fixed=fixed, factor=round(float(factor), 4), status=status,
            applied=applied, reason=reason,
        )
    return Calibration(
        bands=bands,
        n_total=n_total,
        applied=any(estimate.applied for estimate in bands.values()),
        note=NOTE,
    )

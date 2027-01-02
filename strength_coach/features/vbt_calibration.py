"""VBT calibration: historical velocity data -> per-lift, per-rep-count targets.

Deterministic and versioned, never an LLM decision (docs/technical/features/VBT-CALIBRATION.md).

The hard part is not the arithmetic, it is honesty about sparse data. A velocity target
derived from four sets is not the same object as one derived from two hundred, so every
target carries its `scope`, `n_sets` and `n_sessions`, and when nothing adequate exists the
result is *no target* rather than a plausible number.
"""

from __future__ import annotations

import copy
import hashlib
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, cast

import numpy as np
import pandas as pd

from strength_coach.domain import rir as rir_mod
from strength_coach.utils import exercises, stats

METHOD_VERSION = "2.3.0"

# The primary fit uses the last 12 weeks; a lift or rep count that falls below its gates in
# that window falls back to the full history (DEC-VBT-14). Recent data tracks strength change;
# the fallback keeps a sparse lift from silently losing its target.
RECENCY_WINDOW_DAYS = 84

# The fit accepts RIR 0-4 by default (DEC-RIR-06); the band itself is
# profile/YAML policy (`vbt.fit_rir_low/high`, issue #98 PR 3) carried in
# CalibrationParams. The *target* band stays the per-lift 2-3 band; the
# wider fit band exists because load and RIR move together and the regression carries RIR.
# The flat median fallback, however, is computed from the target band only: a median that
# mixes maximal and easier sets describes another effort, not the band the target is labelled
# with. A group with no set in the target band keeps the wide-band median but says so
# (`median_rir_matched = False`), rather than presenting it as an equal target.

# A fitted line is still issued below this explained-variance threshold; the label is what
# changes. The residual band already widens with the misfit, and refusing a line would silently
# drop a target the lift has data for. 0.5 is a descriptive floor ("the line explains less
# than half the variance"), not a policy cutoff.
MIN_FIT_R2 = 0.5


@dataclass(frozen=True)
class CalibrationParams:
    """Every number the calibration depends on. Changing any of these changes the output."""

    k: float = 2.0                     # robust band width in MADs
    min_relative_spread: float = 0.05  # floor so a degenerate sample cannot collapse the band
    reps_min: int = 1
    reps_max: int = 8                  # velocity targets are only meaningful for short sets
    min_sets_lift: int = 12
    min_sessions_lift: int = 3
    min_sets_family: int = 24
    # A warm-up-range load has no informative velocity target, so a set must be at least this
    # fraction of the lift's estimated maximum to calibrate from.
    min_load_fraction: float = 0.60
    # A load-velocity line needs load variation, not just enough sets.
    min_distinct_loads: int = 3
    min_load_span: float = 0.10
    # A pooled fit needs at least two rep counts to estimate the rep term.
    min_distinct_reps: int = 2
    # Fit RIR band, velocity-outlier rejection and pooled per-rep gate
    # (issue #98 PR 3): profile/YAML policy, supplied through
    # VbtSettings in production; defaults seed direct construction.
    fit_rir_low: int = 0
    fit_rir_high: int = 4
    outlier_k: float = 4.0
    outlier_min_group: int = 5
    outlier_passes: int = 2
    pooled_min_sets_per_rep: int = 3
    # The RIR band a target is labelled with (`vbt.target_rir_low/high`). Not in `as_dict`:
    # each target already records its band, and adding it there would move calibration ids.
    target_rir_low: int = field(default_factory=lambda: rir_mod.committed_target()[0])
    target_rir_high: int = field(default_factory=lambda: rir_mod.committed_target()[1])

    @property
    def target_band(self) -> tuple[int, int]:
        """The default target band; a per-exercise override still wins."""
        return (self.target_rir_low, self.target_rir_high)

    def as_dict(self) -> dict:
        return {
            "k": self.k,
            "min_relative_spread": self.min_relative_spread,
            "reps_min": self.reps_min,
            "reps_max": self.reps_max,
            "min_sets_lift": self.min_sets_lift,
            "min_sessions_lift": self.min_sessions_lift,
            "min_sets_family": self.min_sets_family,
            "min_load_fraction": self.min_load_fraction,
            "min_distinct_loads": self.min_distinct_loads,
            "min_load_span": self.min_load_span,
            "min_distinct_reps": self.min_distinct_reps,
            "fit_rir_low": self.fit_rir_low,
            "fit_rir_high": self.fit_rir_high,
            "outlier_k": self.outlier_k,
            "outlier_min_group": self.outlier_min_group,
            "outlier_passes": self.outlier_passes,
            "pooled_min_sets_per_rep": self.pooled_min_sets_per_rep,
        }


@dataclass(frozen=True)
class CalibrationTarget:
    """A velocity target for one lift at one rep count, with its provenance."""

    exercise_id: str
    scope: str                 # "lift" | "family" | "lift_pooled" | "family_pooled" | "none"
    rep_count: int
    rir_band: tuple[int, int]
    velocity_median: float | None
    velocity_low: float | None
    velocity_high: float | None
    n_sets: int
    n_sessions: int
    velocity_mad: float | None = None
    vbt_family: str | None = None
    source: str = "computed"
    method_version: str = METHOD_VERSION
    params: dict = field(default_factory=dict)
    velocity_slope: float | None = None
    velocity_intercept: float | None = None
    velocity_rir_coef: float | None = None
    velocity_residual_mad: float | None = None
    load_min: float | None = None
    load_max: float | None = None
    fit_method: str = "median"
    velocity_rep_coef: float | None = None
    reps_min: int | None = None
    reps_max: int | None = None
    # Explained variance of a fitted line/pooled model, and its honest label (`ok`/`weak`).
    # None for a flat median target, which is not a fit.
    velocity_r2: float | None = None
    fit_quality: str | None = None
    # False when no set actually sat in the target RIR band, so the flat median came from the
    # wider fit band and is not a same-effort target. Always True for a median drawn in-band.
    median_rir_matched: bool = True
    # First date of the sets behind this target. It shows whether the recent window or the
    # all-history fallback produced it (DEC-VBT-14); None for legacy rows.
    window_start: str | None = None

    @property
    def is_available(self) -> bool:
        return self.scope != "none" and self.velocity_median is not None


@dataclass
class CalibrationResult:
    """Fitted velocity profile and quality diagnostics for a lift."""

    targets: list[CalibrationTarget]
    excluded: dict[str, int]          # exclusion criterion -> rows removed
    params: dict
    # Why a rep count has no target, per (exercise_id, rep_count): the athlete is told what
    # the gap is (qualifying sets, sessions, loads) instead of only that no target exists.
    notes: dict | None = None

    @property
    def reasons(self) -> dict:
        """Per rep count, why no target was produced (empty when every bucket fitted)."""
        return self.notes or {}

    def lookup(self, exercise_id: str, rep_count: int) -> CalibrationTarget | None:
        """Find a target, preferring lift scope over family over pooled."""
        candidates = [
            t for t in self.targets
            if t.exercise_id == exercise_id and t.rep_count == rep_count and t.is_available
        ]
        if not candidates:
            return None
        order = {"lift": 0, "family": 1, "lift_pooled": 2, "family_pooled": 3}
        return sorted(candidates, key=lambda t: order.get(t.scope, 9))[0]


class RecentCalibration:
    """A recent-window calibration with an all-history fallback per lookup.

    The window is the primary source because it tracks current strength. When a lift or rep
    count has no target in the window (too few sets, sessions or loads), the full history is
    used instead of dropping the target. The target's window_start records which frame
    produced it, so a fallback is visible rather than silent (DEC-VBT-14).
    """

    def __init__(
        self, recent: CalibrationResult, full: CalibrationResult, window_days: int
    ) -> None:
        self.recent = recent
        self.full = full
        self.window_days = window_days
        self.targets = [*recent.targets, *full.targets]
        self.excluded = recent.excluded
        self.params = recent.params
        self.notes = {**(getattr(full, "notes", None) or {}), **(getattr(recent, "notes", None) or {})}

    def lookup(self, exercise_id: str, rep_count: int) -> CalibrationTarget | None:
        return self.recent.lookup(exercise_id, rep_count) or self.full.lookup(
            exercise_id, rep_count
        )


@lru_cache(maxsize=1)
def default_params() -> CalibrationParams:
    return CalibrationParams()


def _frame_digest(
    sets: pd.DataFrame,
    params: CalibrationParams,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    columns = tuple(str(column) for column in sets.columns)
    values = (
        pd.util.hash_pandas_object(sets, index=True).to_numpy().tobytes()
        if not sets.empty else b""
    )
    families = repr(
        sorted(
            (eid, dict(entity).get("vbt_family"))
            for eid, entity in (entities or {}).items()
        )
    ).encode()
    material = (
        repr(columns).encode() + values + repr((params.as_dict(), params.target_band)).encode() + families
    )
    return hashlib.sha256(METHOD_VERSION.encode() + material).hexdigest()


_CALIBRATION_CACHE: dict[str, CalibrationResult] = {}
_CALIBRATION_CACHE_LOCK = threading.Lock()
_CALIBRATION_CACHE_MAX = 8


def calibrate(
    sets: pd.DataFrame,
    *,
    params: CalibrationParams | None = None,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
) -> CalibrationResult:
    """Build calibration targets from clean, enriched sets, cached by immutable frame content."""
    effective = params or default_params()
    effective_entities = (
        entities if entities is not None else exercises.taxonomy().entities
    )
    digest = _frame_digest(sets, effective, effective_entities)
    with _CALIBRATION_CACHE_LOCK:
        cached = _CALIBRATION_CACHE.get(digest)
    if cached is not None:
        # Callers may annotate or sort their result; never let that mutate the cache.
        return copy.deepcopy(cached)
    result = _calibrate_uncached(
        sets, params=effective, entities=effective_entities
    )
    with _CALIBRATION_CACHE_LOCK:
        if len(_CALIBRATION_CACHE) >= _CALIBRATION_CACHE_MAX:
            _CALIBRATION_CACHE.pop(next(iter(_CALIBRATION_CACHE)))
        _CALIBRATION_CACHE[digest] = copy.deepcopy(result)
    return result


def calibrate_recent(
    sets: pd.DataFrame,
    for_date: str,
    *,
    window_days: int = RECENCY_WINDOW_DAYS,
    params: CalibrationParams | None = None,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
) -> CalibrationResult | RecentCalibration:
    """Calibrate on the recent window, with the full history as a per-lookup fallback.

    Recent sets track a changing strength level. A lift or rep count with no target in the
    window falls back to all history instead of losing the target; the target's window_start
    records which frame produced it (DEC-VBT-14). `params` carries the profile's calibration
    gates (DEC-VBT-15).
    """
    if sets.empty:
        return CalibrationResult(
            targets=[], excluded={}, params=(params or default_params()).as_dict()
        )
    full = calibrate(sets, params=params, entities=entities)
    if "date" not in sets:
        return full
    cutoff = pd.Timestamp(for_date) - pd.Timedelta(days=window_days)
    recent = sets[sets["date"] >= cutoff]
    if recent.empty or len(recent) == len(sets):
        return full
    return RecentCalibration(
        calibrate(recent, params=params, entities=entities), full, window_days
    )


def _calibrate_uncached(
    sets: pd.DataFrame,
    *,
    params: CalibrationParams | None = None,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
) -> CalibrationResult:
    """Build calibration targets from clean, enriched sets.

    Expects the output of `features.derived.enrich` (needs `velocity_present`, `rir_class`,
    `e1rm_kg`).
    """
    params = params or default_params()
    entities = entities if entities is not None else exercises.taxonomy().entities
    family_of = {
        eid: (dict(entity).get("vbt_family") or None)
        for eid, entity in entities.items()
    }

    excluded: dict[str, int] = {}
    frame = sets.copy()
    excluded["not_vbt_lift"] = int(
        (~frame["exercise_id"].map(lambda e: family_of.get(str(e)) is not None)).sum()
    )
    frame = frame[frame["exercise_id"].map(lambda e: family_of.get(str(e)) is not None)].copy()

    def drop(mask: pd.Series, reason: str) -> None:
        nonlocal frame
        excluded[reason] = int(mask.sum())
        frame = frame[~mask].copy()

    drop(~frame["velocity_present"], "no_velocity")
    drop(~frame["is_working_set"], "warmup")                     # DEC-RIR-01
    drop(~frame["rir_class"].eq("effort"), "no_effort_rating")

    # The fit band is wider than the target band: RIR is a covariate, not a filter, so the
    # line can use the full legal range while the issued target stays at the 2-3 band.
    in_band = [
        rir_mod.within_window(rir, params.fit_rir_low, params.fit_rir_high)
        for rir in frame["rir"]
    ]
    frame = frame[pd.Series(in_band, index=frame.index, dtype=bool)].copy()

    drop(~frame["reps"].between(params.reps_min, params.reps_max), "reps_out_of_range")
    drop(frame["load_basis"].eq("unknown"), "load_basis_unknown")
    drop(frame["flags"].str.contains("REPS_TYPO", na=False), "reps_typo")

    # Warm-up-range loads carry no useful velocity information.
    if not frame.empty:
        best = frame.groupby("exercise_id")["e1rm_kg"].transform("max")
        too_light = frame["e1rm_kg"].notna() & (frame["e1rm_kg"] < best * params.min_load_fraction)
        frame = frame[~too_light].copy()
        excluded["load_too_light"] = int(too_light.sum())

    if frame.empty:
        return CalibrationResult(targets=[], excluded=excluded, params=params.as_dict())

    frame = frame.assign(vbt_family=frame["exercise_id"].map(lambda e: family_of.get(e)))
    frame = _drop_velocity_outliers(
        frame, k=params.outlier_k, min_group=params.outlier_min_group,
        passes=params.outlier_passes,
    )

    targets: list[CalibrationTarget] = []
    notes: dict = {}
    for (exercise_id, reps), group in frame.groupby(["exercise_id", "reps"]):
        target = _target_from_group(
            group, exercise_id=str(exercise_id), reps=int(cast(Any, reps)), scope="lift",
            params=params, vbt_family=family_of.get(str(exercise_id)),
        )
        counts = {
            "sets": int(len(group)),
            "sessions": int(group["date"].nunique()),
            "distinct_loads": int(group["load_kg"].nunique()),
            "needs_sets": int(params.min_sets_lift),
            "needs_sessions": int(params.min_sessions_lift),
        }
        if target is None:
            notes[(str(exercise_id), int(cast(Any, reps)))] = {**counts, "reason": "no_fit"}
        elif len(group) < params.min_sets_lift:
            notes[(str(exercise_id), int(cast(Any, reps)))] = {**counts, "reason": "too_few_sets"}
        elif group["date"].nunique() < params.min_sessions_lift:
            notes[(str(exercise_id), int(cast(Any, reps)))] = {**counts, "reason": "too_few_sessions"}
        else:
            targets.append(target)

    # Family fallback fills the rep counts a lift could not support on its own.
    covered = {(t.exercise_id, t.rep_count) for t in targets}
    for (_family, reps), group in frame.dropna(subset=["vbt_family"]).groupby(["vbt_family", "reps"]):
        if len(group) < params.min_sets_family:
            continue
        members = group["exercise_id"].unique()
        for exercise_id in members:
            if (str(exercise_id), int(cast(Any, reps))) in covered:
                continue
            target = _target_from_group(
                group, exercise_id=str(exercise_id), reps=int(cast(Any, reps)), scope="family",
                params=params, vbt_family=str(_family),
            )
            if target:
                targets.append(target)

    # Pooled rep-count fallback: only for a rep count no line or family target covers.
    covered = {(t.exercise_id, t.rep_count) for t in targets}
    for exercise_id, group in frame.groupby("exercise_id"):
        pooled, _status, _reason = pooled_fit(group, params)
        if pooled is None:
            continue
        for rep in range(max(1, params.reps_min), params.reps_max + 1):
            if (str(exercise_id), rep) in covered:
                continue
            target = _pooled_target(
                exercise_id=str(exercise_id),
                rep=rep,
                pooled=pooled,
                rir_band=rir_mod.target_for(str(exercise_id), params.target_band),
                vbt_family=family_of.get(str(exercise_id)),
                params=params,
            )
            if target is not None:
                targets.append(target)

    return CalibrationResult(
        targets=targets, excluded=excluded, params=params.as_dict(), notes=notes,
    )


def _target_from_group(
    group: pd.DataFrame,
    *,
    exercise_id: str,
    reps: int,
    scope: str,
    params: CalibrationParams,
    vbt_family: str | None = None,
) -> CalibrationTarget | None:
    band = rir_mod.target_for(exercise_id, params.target_band)
    # The target is labelled with `band`; its flat fallback must describe that effort. The
    # regression may use the wider fit band, but a median of maximal and easier sets is not a
    # 2-3 RIR target. When the group has no set in the band there is nothing better to draw
    # from, so the wide median is kept and marked as unmatched rather than silently passing.
    in_band = group[
        group["rir"].map(lambda value: rir_mod.within_window(cast(Any, value), *band))
    ]
    matched = not in_band.empty
    sample = in_band if matched else group
    velocities = sample["velocity_mps"].to_numpy(dtype="float64")
    if velocities.size == 0:
        return None
    median = stats.median(velocities)
    spread = stats.mad(velocities)
    low, high = stats.robust_band(
        velocities, k=params.k, min_relative_spread=params.min_relative_spread
    )
    if not np.isfinite(median):
        return None
    line = _line_fit(group, params)
    r2 = None
    quality = None
    if line is not None:
        if np.isfinite(line["r2"]):
            r2 = round(float(line["r2"]), 4)
        quality = "ok" if r2 is not None and r2 >= MIN_FIT_R2 else "weak"
    return CalibrationTarget(
        exercise_id=exercise_id,
        scope=scope,
        rep_count=reps,
        rir_band=band,
        velocity_median=round(float(median), 4),
        velocity_low=round(float(low), 4),
        velocity_high=round(float(high), 4),
        n_sets=int(len(group)),
        n_sessions=int(group["date"].nunique()),
        velocity_mad=round(float(spread), 4) if np.isfinite(spread) else None,
        vbt_family=vbt_family,
        params=params.as_dict(),
        velocity_slope=round(float(line["slope"]), 6) if line else None,
        velocity_intercept=round(float(line["intercept"]), 4) if line else None,
        velocity_rir_coef=(
            round(float(line["rir_coef"]), 4) if line and line["rir_coef"] is not None else None
        ),
        velocity_residual_mad=(
            round(float(line["residual_mad"]), 4) if line else None
        ),
        load_min=round(float(line["load_min"]), 2) if line else None,
        load_max=round(float(line["load_max"]), 2) if line else None,
        fit_method="line" if line else "median",
        velocity_r2=r2,
        fit_quality=quality,
        median_rir_matched=matched,
        window_start=str(pd.Timestamp(group["date"].min()).date()),
    )


def _line_fit(group: pd.DataFrame, params: CalibrationParams) -> dict | None:
    """Fit `mean velocity ~ load + RIR` when the group has enough load variation.

    The line is only worth issuing where load actually varies; a single-load block would
    produce a slope of zero and a confident-looking target that is just the median again.
    """
    loads = group["load_kg"].to_numpy(dtype="float64")
    velocities = group["velocity_mps"].to_numpy(dtype="float64")
    rirs = group["rir"].to_numpy(dtype="float64")
    if loads.size < params.min_sets_lift:
        return None
    if np.unique(loads).size < params.min_distinct_loads:
        return None
    top = float(loads.max())
    if top <= 0 or (top - float(loads.min())) / top < params.min_load_span:
        return None
    if np.ptp(rirs) > 0:
        design = np.column_stack([np.ones_like(loads), loads, rirs])
    else:
        design = np.column_stack([np.ones_like(loads), loads])
    beta, *_ = np.linalg.lstsq(design, velocities, rcond=None)
    slope = float(beta[1])
    if not np.isfinite(slope) or slope >= 0:
        return None
    predicted = design @ beta
    residual = velocities - predicted
    total = float(np.sum((velocities - velocities.mean()) ** 2))
    return {
        "slope": slope,
        "intercept": float(beta[0]),
        "rir_coef": float(beta[2]) if design.shape[1] == 3 else None,
        "residual_mad": stats.mad(residual),
        "r2": 1.0 - float(np.sum(residual ** 2)) / total if total > 0 else float("nan"),
        "load_min": float(loads.min()),
        "load_max": top,
    }


def _drop_velocity_outliers(
    frame: pd.DataFrame, *, k: float, min_group: int, passes: int
) -> pd.DataFrame:
    """Iteratively drop sets whose velocity is far from their (lift, rep) group centre.

    Pass count, group floor and width are supplied policy: this removes
    obvious device glitches, not legitimate spread.
    """
    out = frame.copy()
    for _ in range(passes):
        keep = pd.Series(True, index=out.index)
        for _, group in out.groupby(["exercise_id", "reps"]):
            if len(group) < min_group:
                continue
            median = stats.median(group["velocity_mps"])
            spread = stats.mad(group["velocity_mps"]) or 0.0
            if spread <= 0:
                continue
            distance = (group["velocity_mps"] - median).abs()
            keep.loc[group.index] = distance <= k * spread
        if keep.all():
            break
        out = out[keep]
    return out


def pooled_fit(
    group: pd.DataFrame, params: CalibrationParams
) -> tuple[dict | None, str, str | None]:
    """Two-stage pooled fit across the lift's rep counts.

    Stage 1 estimates a shared load/RIR slope with a categorical intercept per rep count.
    Stage 2 fits a weighted straight line through those intercepts against rep number: that
    is the rep effect used to reach a rep count with no set of its own.

    Estimating the rep trend from the between-rep intercepts matters. A single raw regression
    of velocity on load + reps lets the load/reps correlation (heavy sets have few reps) flip
    the sign of the rep term; on the reference data it comes out positive and the fit would be
    refused. The two-stage form keeps the load slope identified within rep counts and reads
    the rep effect from where the rep counts actually differ.

    A non-negative rep coefficient, a non-negative load slope or fewer than two rep counts
    with at least three sets is refused rather than issued.
    """
    if group.empty:
        return None, "no_data", "no stored sets"
    counts = group["reps"].astype(int).value_counts()
    kept_reps = counts[counts >= params.pooled_min_sets_per_rep].index
    frame = group[group["reps"].astype(int).isin(kept_reps)]
    rep_values = (
        np.unique(frame["reps"].to_numpy(dtype=float))
        if not frame.empty else np.array([], dtype=float)
    )
    if rep_values.size < max(2, params.min_distinct_reps):
        return None, "insufficient", (
            f"fewer than {max(2, params.min_distinct_reps)} rep counts "
            f"with at least {params.pooled_min_sets_per_rep} sets"
        )
    loads = frame["load_kg"].to_numpy(dtype="float64")
    velocities = frame["velocity_mps"].to_numpy(dtype="float64")
    reps = frame["reps"].to_numpy(dtype="float64")
    rirs = frame["rir"].to_numpy(dtype="float64")
    if loads.size < params.min_sets_lift:
        return None, "insufficient", f"fewer than {params.min_sets_lift} clean sets"
    if np.unique(loads).size < params.min_distinct_loads:
        return None, "insufficient", "fewer than 3 distinct loads"
    top = float(loads.max())
    if top <= 0 or (top - float(loads.min())) / top < params.min_load_span:
        return None, "insufficient", "load range too narrow for a slope"

    base = float(rep_values[0])
    columns = [np.ones_like(loads), loads]
    has_rir = np.ptp(rirs) > 0
    if has_rir:
        columns.append(rirs)
    columns.extend([(reps == rep).astype(float) for rep in rep_values[1:]])
    design = np.column_stack(columns)
    beta, *_ = np.linalg.lstsq(design, velocities, rcond=None)
    slope = float(beta[1])
    if not np.isfinite(slope) or slope >= 0:
        return None, "insufficient", "no usable load trend"
    index = 2
    rir_coef: float | None = None
    if has_rir:
        rir_coef = float(beta[index])
        index += 1
    per_rep = {base: float(beta[0])}
    for offset, rep in enumerate(rep_values[1:]):
        per_rep[float(rep)] = float(beta[0] + beta[index + offset])

    weights = np.array([float(counts[int(rep)]) for rep in rep_values])
    xs = rep_values.astype(float)
    ys = np.array([per_rep[float(rep)] for rep in rep_values])
    total_weight = float(weights.sum())
    x_bar = float((weights * xs).sum() / total_weight)
    y_bar = float((weights * ys).sum() / total_weight)
    denominator = float((weights * (xs - x_bar) ** 2).sum())
    if denominator <= 0:
        return None, "insufficient", "rep counts do not vary"
    rep_coef = float((weights * (xs - x_bar) * (ys - y_bar)).sum() / denominator)
    if not np.isfinite(rep_coef) or rep_coef >= 0:
        return None, "insufficient", "no usable reps trend"
    intercept = y_bar - rep_coef * x_bar

    predicted = intercept + rep_coef * reps + slope * loads + (rir_coef or 0.0) * rirs
    residual = velocities - predicted
    spread = float(stats.mad(residual))
    if not np.isfinite(spread):
        return None, "insufficient", "no usable residual spread"
    total = float(np.sum((velocities - velocities.mean()) ** 2))
    return (
        {
            "slope": slope,
            "intercept": intercept,
            "rep_coef": rep_coef,
            "rir_coef": rir_coef,
            "residual_mad": spread,
            "r2": 1.0 - float(np.sum(residual ** 2)) / total if total > 0 else float("nan"),
            "load_min": float(loads.min()),
            "load_max": top,
            "reps_min": int(xs.min()),
            "reps_max": int(xs.max()),
            "reference_load": float(np.median(loads)),
            "n_sets": int(loads.size),
            "n_sessions": int(frame["date"].nunique()),
            "window_start": str(pd.Timestamp(frame["date"].min()).date()),
        },
        "fitted",
        None,
    )


def _pooled_target(
    *,
    exercise_id: str,
    rep: int,
    pooled: dict,
    rir_band: tuple[int, int],
    vbt_family: str | None,
    params: CalibrationParams,
) -> CalibrationTarget | None:
    rir_mid = (rir_band[0] + rir_band[1]) / 2
    value = (
        pooled["intercept"]
        + pooled["slope"] * pooled["reference_load"]
        + pooled["rep_coef"] * rep
        + (pooled["rir_coef"] or 0.0) * rir_mid
    )
    if not np.isfinite(value) or value <= 0:
        return None
    half = 2.0 * pooled["residual_mad"] if pooled["residual_mad"] > 0 else max(0.02, value * 0.05)
    r2 = pooled.get("r2")
    r2 = round(float(r2), 4) if r2 is not None and np.isfinite(r2) else None
    # A pooled model reaches the target band through its RIR coefficient. Without one (every
    # fitted set shared the same RIR) the value is not band-adjusted, so it is labelled that way.
    adjusted = pooled.get("rir_coef") is not None
    return CalibrationTarget(
        exercise_id=exercise_id,
        scope="lift",
        rep_count=rep,
        rir_band=rir_band,
        velocity_median=round(float(value), 4),
        velocity_low=round(float(value - half), 4),
        velocity_high=round(float(value + half), 4),
        n_sets=pooled["n_sets"],
        n_sessions=pooled["n_sessions"],
        velocity_mad=round(float(pooled["residual_mad"]), 4),
        vbt_family=vbt_family,
        params=params.as_dict(),
        velocity_slope=round(float(pooled["slope"]), 6),
        velocity_intercept=round(float(pooled["intercept"]), 4),
        velocity_rir_coef=(
            round(float(pooled["rir_coef"]), 4) if pooled["rir_coef"] is not None else None
        ),
        velocity_residual_mad=round(float(pooled["residual_mad"]), 4),
        load_min=round(float(pooled["load_min"]), 2),
        load_max=round(float(pooled["load_max"]), 2),
        fit_method="pooled",
        velocity_rep_coef=round(float(pooled["rep_coef"]), 6),
        reps_min=int(pooled["reps_min"]),
        reps_max=int(pooled["reps_max"]),
        velocity_r2=r2,
        fit_quality=("ok" if r2 is not None and r2 >= MIN_FIT_R2 else "weak"),
        median_rir_matched=adjusted,
        window_start=pooled.get("window_start"),
    )


def summarize(result: CalibrationResult) -> pd.DataFrame:
    """One row per (lift, rep count, scope) — for the CLI and for tests."""
    rows = [
        {
            "exercise_id": t.exercise_id,
            "rep_count": t.rep_count,
            "scope": t.scope,
            "median": t.velocity_median,
            "low": t.velocity_low,
            "high": t.velocity_high,
            "n_sets": t.n_sets,
            "n_sessions": t.n_sessions,
        }
        for t in result.targets
    ]
    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame
    order = {"lift": 0, "family": 1, "lift_pooled": 2, "family_pooled": 3}
    return frame.sort_values(
        ["exercise_id", "rep_count", "scope"],
        key=lambda s: s.map(order) if s.name == "scope" else s,
    ).reset_index(drop=True)

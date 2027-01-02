"""Derived metrics computed on top of clean sets.

This is the boundary where "what happened" becomes "what it means numerically". Everything
here is a pure transform over a clean-set frame, so the critique, the prescription engine and
the backtest harness can all call the same functions and cannot disagree.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, cast

import numpy as np
import pandas as pd

from strength_coach.domain import e1rm as e1rm_mod
from strength_coach.domain import rir as rir_mod
from strength_coach.utils import exercises, numeric


def e1rm_applicable(entity_props: dict) -> bool:
    """Whether an e1RM is a meaningful quantity for this exercise.

    Explicit config wins; otherwise a structural rule: a movement supports an e1RM when it
    is loadable, not time-based, and does not carry bodyweight in the load column.
    """
    if "e1rm_applicable" in entity_props:
        return bool(entity_props["e1rm_applicable"])
    return bool(
        entity_props.get("loadable", True)
        and not entity_props.get("time_based", False)
        and not entity_props.get("bodyweight_type", False)
    )


def add_e1rm_inputs(
    frame: pd.DataFrame,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
) -> pd.DataFrame:
    """Attach the applicability mask and the load column e1RM should use.

    The load used is total mass when the basis implies it (a bodyweight movement logged as
    a total, or a plate added to bodyweight) and the external load otherwise. This is the
    only place that decision is made, so e1RM cannot be computed from an ambiguous number.
    """
    out = frame.copy()
    taxonomy = entities if entities is not None else exercises.taxonomy().entities
    # Decided once per exercise; a history repeats each lift hundreds of times.
    applicable = {
        exercise_id: e1rm_applicable(dict(taxonomy.get(str(exercise_id), {})))
        for exercise_id in out["exercise_id"].unique()
    }
    out["e1rm_applicable"] = [applicable[value] for value in out["exercise_id"]]
    implied_total = out["load_basis"].isin(["external", "bodyweight_total", "added"])
    out["e1rm_load_kg"] = out["total_load_kg"].where(implied_total, out["load_kg"])
    return out


def add_e1rm(
    frame: pd.DataFrame,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    max_reliable_reps: int = e1rm_mod.MAX_RELIABLE_REPS,
    max_usable_reps: int = e1rm_mod.MAX_USABLE_REPS,
) -> pd.DataFrame:
    """Vectorised e1RM via `domain.e1rm.epley_denominator`, with its rep caps.

    Warm-up sets (DEC-RIR-01) contribute no RIR adjustment: extrapolating a warm-up to a
    maximum is meaningless. They are excluded by requiring `rir_class == "effort"`.
    """
    out = add_e1rm_inputs(frame, entities)
    load = out["e1rm_load_kg"]
    reps = out["reps"]
    rir = out["rir"]

    rir_usable = out["rir_class"].eq("effort") & rir.between(0, 5)
    valid = (
        load.notna() & (load > 0)
        & reps.notna() & (reps > 0) & (reps <= max_usable_reps)
        & out["e1rm_applicable"].fillna(False).astype(bool)
    )

    # epley_denominator is scalar-typed for ordinary callers, but its arithmetic is
    # vectorised here over pandas Series; keep the one formula while narrowing for pyright.
    plain = load * e1rm_mod.epley_denominator(cast(Any, reps))
    adjusted = load * e1rm_mod.epley_denominator(cast(Any, reps), cast(Any, rir))

    out["e1rm_kg"] = np.where(valid, np.where(rir_usable, adjusted, plain), np.nan)
    out["e1rm_method"] = np.where(
        valid & rir_usable, "epley_plus_rir", np.where(valid, "epley", cast(Any, None))
    )
    out["e1rm_quality"] = np.where(
        valid, np.where(reps <= max_reliable_reps, "ok", "degraded"), cast(Any, None)
    )
    return out


def add_velocity_flags(frame: pd.DataFrame) -> pd.DataFrame:
    """One boolean for the whole telemetry block (DQ-SENT-01).

    The export writes 0.000000 when the device was not used. Because all telemetry columns
    are zero on exactly the same rows, a single presence flag is sufficient and safer than
    testing each column independently.
    """
    out = frame.copy()
    # One definition, shared with the cleaner: a zero reading is a sentinel, not a measurement.
    out["velocity_present"] = numeric.positive_measurement_present(out["velocity_mps"])
    return out


def add_effort_fields(
    frame: pd.DataFrame,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    target_band: tuple[int, int] | None = None,
) -> pd.DataFrame:
    """Target-window membership per set, using the single RIR implementation.

    These columns describe history against the shipped target band: the enriched frame is
    built without an athlete profile, and no prescription reads them.
    """
    out = frame.copy()
    band = target_band or rir_mod.committed_target()
    out["rir_target_low"] = out["exercise_id"].map(
        lambda e: rir_mod.target_for(str(e), band)[0]
    )
    out["rir_target_high"] = out["exercise_id"].map(
        lambda e: rir_mod.target_for(str(e), band)[1]
    )
    out["in_rir_window"] = [
        rir_mod.within_window(rir, int(low), int(high))
        for rir, low, high in zip(
            out["rir"], out["rir_target_low"], out["rir_target_high"], strict=True
        )
    ]
    # Power work is quality-limited, not RIR-scored (DEC-POWER-02). Its RIR value is not a
    # target, so it is excluded from the window rather than counted as a failure.
    out["rir_target_low"] = out["rir_target_low"].astype("Float64")
    out["rir_target_high"] = out["rir_target_high"].astype("Float64")
    out["in_rir_window"] = out["in_rir_window"].astype("boolean")
    taxonomy = entities if entities is not None else exercises.taxonomy().entities
    power_ids = {
        exercise_id for exercise_id, props in taxonomy.items()
        if props.get("pattern") == "power_jump"
    }
    power_mask = out["exercise_id"].astype(str).isin(power_ids)
    out.loc[power_mask, "rir_target_low"] = pd.NA
    out.loc[power_mask, "rir_target_high"] = pd.NA
    out.loc[power_mask, "in_rir_window"] = pd.NA
    return out


def enrich(
    clean_sets: pd.DataFrame,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    max_reliable_reps: int = e1rm_mod.MAX_RELIABLE_REPS,
    max_usable_reps: int = e1rm_mod.MAX_USABLE_REPS,
    target_band: tuple[int, int] | None = None,
) -> pd.DataFrame:
    """Apply every per-set derived metric, in dependency order.

    The rep caps default to the thresholds-YAML values
    (`domain.e1rm`); a prescription caller with profile-resolved
    thresholds passes its caps so a UI override judges the
    flag-off basis frame exactly as the Rust document states.
    `target_band` is the shipped RIR band when the caller already holds its document.
    """
    out = add_e1rm(
        clean_sets,
        entities,
        max_reliable_reps=max_reliable_reps,
        max_usable_reps=max_usable_reps,
    )
    out = add_velocity_flags(out)
    out = add_effort_fields(out, entities, target_band=target_band)
    return out


def working_sets(frame: pd.DataFrame) -> pd.DataFrame:
    """Working sets only: excludes warm-ups (DEC-RIR-01)."""
    return frame[frame["is_working_set"]]


def effort_sets(frame: pd.DataFrame) -> pd.DataFrame:
    """Sets carrying a genuine effort rating, excluding warm-ups and missing RIR."""
    return frame[frame["rir_class"].eq("effort")]

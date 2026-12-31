"""The load catalogue shipped with an issued plan (WP0 D9, issue #137).

The phone must be able to substitute an exercise with no connection, and the replacement load is
a training decision. So the server ships the *decision* — one entry per taxonomy exercise.

Flag-on, the Rust resolver returns the exact table
(`load-catalogue/v2`, issue #137 option B) in the same call as
the plan: load and effective RIR per exercise x essential/
accessory x reps x RIR, plus set cap/delta, dose, availability
and VBT targets by rep count. The phone is lookup only; no
modifier tail arithmetic applies to v2. This module's Python
builder remains the flag-off path only and still emits the v1
scalar contract below; `prescription_from_catalogue` verifies
a client-applied replacement against whichever version was
issued, mirroring the client's lookup/tail exactly.

Entry shape (`load-catalogue/v1`):

    {
      "load_source": "e1rm" | "double_progression" | "bodyweight" | "power",
      "base_load_kg": float | None,        # e1RM load base, already decayed and calibrated
      "accessory_load_kg": float | None,   # held double-progression load
      "increment_kg": float,
      "bodyweight": bool,
      "power": bool
    }
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from strength_coach.domain.e1rm import epley_denominator
from strength_coach.prescribe import config as config_mod
from strength_coach.prescribe import engine, gather, loads, templates
from strength_coach.prescribe.store_view import StoreView
from strength_coach.utils import exercises as exercises_mod
from strength_coach.utils import pattern_registry

CATALOGUE_VERSION = "load-catalogue/v1"
CATALOGUE_VERSION_V2 = "load-catalogue/v2"

# A neutral slot shape: the catalogue records the load *base* and the held accessory load, never
# a per-rep target. The client supplies the reps and RIR of the slot it is substituting into.
_SETS = 3
_REPS = 5
_RIR = 2
_REST_S = 120
# Above any configured back-flare erector ceiling, so the dose probe reports the ceiling itself.
_DOSE_PROBE_SETS = 20


def _load_source(props: Mapping[str, Any], *, essential: bool) -> str:
    """The source the replacement path would use for this exercise (DEC-RESOLVER-28)."""
    if props.get("bodyweight_type"):
        return "bodyweight"
    return "e1rm" if essential else "double_progression"


def _slot(
    exercise_id: str, *, essential: bool, props: Mapping[str, Any], sets: int = _SETS
) -> templates.Slot:
    return templates.Slot(
        id=f"catalogue-{'e' if essential else 'a'}-{exercise_id}",
        sets=sets,
        reps_low=_REPS,
        reps_high=_REPS,
        rir_low=_RIR,
        rir_high=_RIR,
        rest_s=_REST_S,
        essential=essential,
        load_source=_load_source(props, essential=essential),
        default_exercise=exercise_id, members=(exercise_id,), role="support" if essential else "accessory",
    )


def _entry(
    item,
    *,
    essential: bool,
    increment_kg: float,
    bodyweight: bool,
    power: bool,
    load_source: str,
) -> dict[str, Any]:
    return {
        "load_source": load_source,
        "base_load_kg": item.e1rm_kg if essential else None,
        "accessory_load_kg": None if essential else item.load_kg,
        "increment_kg": float(increment_kg),
        "bodyweight": bool(bodyweight),
        "power": bool(power),
        # A live back flare replaces an erector load outright and caps its sets, which the e1RM
        # tail cannot express. Both are computed through the session's own dose modifier below.
        "dose_load_kg": None,
        "dose_sets_cap": None,
        # The shipped velocity target, when this lift has a trustworthy calibration. Null means
        # no target, never a reconstructed one.
        "vbt_target": None,
    }


def build_catalogue(
    conn,
    *,
    for_date: str,
    session_type: str,
    thresholds: config_mod.Thresholds | None = None,
) -> dict[str, Any]:
    """Build every entry the phone may need to substitute offline.

    One `RuleContext`, calibration, `StoreView` and `DerivedInputs` pass serve the
    whole catalogue; each entry then runs only the resolver's own item builder
    (`engine.build_item_from_store`) against those shared facts.
    """
    resolved = thresholds if thresholds is not None else config_mod.Thresholds.load()
    template = templates.SessionTemplate.load(session_type)
    from strength_coach.features import vbt_calibration
    from strength_coach.rules import RuleContext

    view = StoreView.from_connection(conn, for_date)
    with view.snapshot():
        context = RuleContext.from_store(
            conn, end=for_date, rep_ranges=template.rep_ranges(),
        )
        # One calibration for the whole catalogue; its lookup is what the plan's own
        # attachment uses.
        calibration = vbt_calibration.calibrate(context.sets)
        derived = gather.derived_inputs(view, window_days=resolved.e1rm_window_days)
        registry = pattern_registry.registry_from_config(
            getattr(view.config, "patterns", None), entities=context.entities,
        )
        exercises: dict[str, Any] = {}
        history = context.sets
        for position, exercise_id in enumerate(sorted(exercises_mod.taxonomy().entities)):
            props = context.entity(exercise_id)
            bodyweight = bool(props.get("bodyweight_type", False))
            power = str(props.get("pattern")) == "power_jump"
            increment = resolved.increment_for(exercise_id)
            source = "power" if power else _load_source(props, essential=True)

            equivalents = exercises_mod.history_equivalents(exercise_id)
            has_history = (
                not history.empty
                and bool(history["exercise_id"].isin(equivalents).any())
            )
            if not has_history and not bodyweight and not power:
                # No stored set can produce a base or a held load. The phone reads the null and asks
                # the athlete for the weight instead of being given an invented one.
                exercises[exercise_id] = {
                    "load_source": source,
                    "base_load_kg": None,
                    "accessory_load_kg": None,
                    "increment_kg": float(increment),
                    "bodyweight": False,
                    "power": False,
                }
                continue

            essential_item, _ = engine.build_item_from_store(
                derived, context, _slot(exercise_id, essential=True, props=props),
                position, resolved, for_date, {}, template,
                exercise_id=exercise_id, registry=registry,
            )
            entry = _entry(
                essential_item,
                essential=not bodyweight and not power,
                increment_kg=increment,
                bodyweight=bodyweight,
                power=power,
                load_source=source,
            )
            if not bodyweight and not power:
                # The accessory path holds the last working load; reuse the resolver's own helper
                # rather than re-deriving it here (the double-progression decision for a replacement
                # is always hold_load).
                found = engine._last_working_set(context, exercise_id)
                entry["accessory_load_kg"] = (
                    loads.round_down(found[0], increment) if found is not None else None
                )
            target = calibration.lookup(exercise_id, _REPS)
            if target is not None and target.velocity_median is not None:
                entry["vbt_target"] = {
                    "target_mps": float(target.velocity_median),
                    "low_mps": target.velocity_low,
                    "high_mps": target.velocity_high,
                    "rep_count": int(target.rep_count),
                    "scope": str(target.scope),
                    "n_sets": int(target.n_sets),
                    "n_sessions": int(target.n_sessions),
                }
            if context.symptom_flare is True and props.get("direct_erector", False):
                # Ask the session's own dose modifier, with a set count above any cap, so the answer
                # is the cap itself rather than a capped copy of the probe's shape.
                probe, _ = engine.build_item_from_store(
                    derived, context,
                    _slot(exercise_id, essential=False, props=props, sets=_DOSE_PROBE_SETS),
                    position, resolved, for_date, {}, template,
                    exercise_id=exercise_id, registry=registry,
                )
                dosed, _ = engine._apply_back_flare_dose((probe,), context, resolved)
                entry["dose_load_kg"] = dosed[0].load_kg
                entry["dose_sets_cap"] = int(dosed[0].sets)
            exercises[exercise_id] = entry

    return {
        "catalogue_version": CATALOGUE_VERSION,
        "as_of": for_date,
        "exercises": exercises,
    }


def shape_from_base(
    groups: list[Mapping[str, Any]] | None,
    *,
    e1rm_kg: float | None,
    load_kg: float | None,
    increment_kg: float,
) -> list[dict[str, Any]]:
    """Re-solve a slot's set groups for a different exercise.

    The group *shape* belongs to the slot the athlete is training, not to the exercise: a top set
    plus back-offs stays a top set plus back-offs after a swap. Only the loads move, through the
    same Epley tail the single-load prefill uses.
    """
    out: list[dict[str, Any]] = []
    for group in groups or []:
        resolved = dict(group)
        reps = int(resolved.get("reps_low") or 1)
        rir = resolved.get("rir_target")
        if e1rm_kg and increment_kg > 0:
            divisor = epley_denominator(reps, float(rir or 0))
            resolved["load_kg"] = loads.round_down(float(e1rm_kg) / divisor, increment_kg)
        else:
            resolved["load_kg"] = load_kg
        out.append(resolved)
    return out


def _v2_cell(values: Any, *, reps: int, rir: int, grid: Mapping[str, Any]) -> tuple[bool, Any]:
    """One exact-table cell: `(in_grid, value)`.

    A scalar (or null) broadcasts to every cell; a list is
    row-major by reps then RIR. Outside the stated grid there
    is no cell and no extrapolation.
    """
    reps_min = int(grid.get("reps_min") or 1)
    reps_max = int(grid.get("reps_max") or 0)
    rir_min = int(grid.get("rir_min") or 0)
    rir_max = int(grid.get("rir_max") or 0)
    if not (reps_min <= reps <= reps_max and rir_min <= rir <= rir_max):
        return False, None
    if isinstance(values, list):
        index = (reps - reps_min) * (rir_max - rir_min + 1) + (rir - rir_min)
        if index >= len(values):
            return False, None
        return True, values[index]
    return True, values


def _prescription_from_catalogue_v2(
    shipped: Mapping[str, Any],
    *,
    exercise_id: str,
    essential: bool,
    reps_low: int,
    rir: int | None,
    sets: int,
    groups: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Verify a v2 client lookup: the exact table, read back.

    Mirrors the client's v2 lookup cell for cell — availability,
    grid bounds (no clamping/extrapolation), scalar broadcast,
    accessory-identical-to-essential, set delta then cap, dose,
    effective RIR and the VBT target at the exact rep count.
    """
    base = {
        "load_kg": None,
        "sets": int(sets),
        "prefill_source": "none",
        "reason": None,
        "set_groups": [],
        "top_set": {"status": "not_applicable", "reason_code": "substituted"},
        "vbt_target": None,
        "effective_rir": None,
    }
    entry = (shipped.get("exercises") or {}).get(exercise_id)
    if not isinstance(entry, Mapping):
        base["reason"] = "no_catalogue_entry"
        return base
    targets = entry.get("vbt_targets") or {}
    if isinstance(targets, Mapping):
        base["vbt_target"] = targets.get(str(int(reps_low)))
    if not entry.get("available", True):
        base["reason"] = entry.get("unavailable_reason") or "catalogue_unavailable"
        return base
    grid = shipped.get("grid") or {}
    # Power work carries no RIR target; its cells are constant
    # across the RIR axis, read at the grid floor. Any other
    # shape without an RIR is not a grid coordinate.
    if rir is None and entry.get("power"):
        rir = int(grid.get("rir_min") or 0)
    if rir is None:
        base["reason"] = "outside_catalogue_grid"
        return base
    shape = entry.get("essential") if essential else (
        entry.get("accessory") or entry.get("essential")
    )
    if not isinstance(shape, Mapping):
        base["reason"] = "no_catalogue_entry"
        return base
    in_grid, load = _v2_cell(shape.get("load_kg"), reps=int(reps_low), rir=int(rir), grid=grid)
    if not in_grid:
        base["reason"] = "outside_catalogue_grid"
        return base
    _, effective_rir = _v2_cell(
        shape.get("effective_rir"), reps=int(reps_low), rir=int(rir), grid=grid
    )
    adjusted_sets = max(1, int(sets) + int(entry.get("sets_delta") or 0))
    cap = entry.get("sets_cap")
    if cap is not None:
        adjusted_sets = min(adjusted_sets, int(cap))
    base["sets"] = adjusted_sets
    base["effective_rir"] = None if effective_rir is None else int(effective_rir)
    if load is None:
        base["reason"] = entry.get("load_unknown_reason") or "no_catalogue_load"
        return base
    if entry.get("dose_load_kg") is not None:
        # The dose ceiling is the load; straight sets only.
        base.update(load_kg=float(load), prefill_source="flare_dose")
        return base
    if entry.get("bodyweight"):
        source = "bodyweight"
    elif entry.get("power"):
        source = "power"
    else:
        source = "catalogue_table"
    base.update(load_kg=float(load), prefill_source=source)
    shaped: list[dict[str, Any]] = []
    for group in groups or []:
        group_rir = group.get("rir_target")
        if group_rir is None and entry.get("power"):
            group_rir = int(grid.get("rir_min") or 0)
        if group_rir is None:
            shaped = []
            break
        group_in_grid, group_load = _v2_cell(
            shape.get("load_kg"),
            reps=int(group.get("reps_low") or 1),
            rir=int(group_rir),
            grid=grid,
        )
        if not group_in_grid or group_load is None:
            shaped = []
            break
        resolved = dict(group)
        resolved["load_kg"] = float(group_load)
        shaped.append(resolved)
    base["set_groups"] = shaped
    return base


def prescription_from_catalogue(
    shipped: Mapping[str, Any] | None,
    *,
    exercise_id: str,
    essential: bool,
    reps_low: int,
    rir: int | None,
    sets: int,
    groups: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """The replacement prescription the phone should have shown, from the shipped catalogue.

    This is the server's verification of a client-applied replacement, and the same function the
    client implements in the deterministic tail. It returns the load, the set count (capped by a
    live erector dose), the source that produced it and a reason when it could not. It never
    consults history: the catalogue is the decision, and a missing base is reported rather than
    re-solved (D9, DEC-RESOLVER-23).
    """
    base = {
        "load_kg": None,
        "sets": int(sets),
        "prefill_source": "none",
        "reason": None,
        # The slot's shape survives a substitution; top-set eligibility does not survive it
        # offline, so it is stated rather than guessed.
        "set_groups": [],
        "top_set": {"status": "not_applicable", "reason_code": "substituted"},
        "vbt_target": None,
        "effective_rir": rir,
    }
    if not shipped:
        base["reason"] = "catalogue_unavailable"
        return base
    if shipped.get("catalogue_version") == CATALOGUE_VERSION_V2:
        return _prescription_from_catalogue_v2(
            shipped,
            exercise_id=exercise_id,
            essential=essential,
            reps_low=reps_low,
            rir=rir,
            sets=sets,
            groups=groups,
        )
    entry = (shipped.get("exercises") or {}).get(exercise_id)
    if not isinstance(entry, Mapping):
        base["reason"] = "no_catalogue_entry"
        return base
    base["vbt_target"] = entry.get("vbt_target")
    # A live erector dose overrides every other load, including bodyweight work, and caps sets.
    # It is a straight-set rule, so the slot's groups do not survive it.
    if entry.get("dose_load_kg") is not None:
        cap = entry.get("dose_sets_cap")
        base.update(
            load_kg=float(entry["dose_load_kg"]),
            sets=min(int(sets), int(cap)) if cap else int(sets),
            prefill_source="flare_dose",
        )
        return base
    increment = float(entry.get("increment_kg") or 0)
    if entry.get("bodyweight"):
        base.update(load_kg=0.0, prefill_source="bodyweight")
        base["set_groups"] = shape_from_base(
            groups, e1rm_kg=None, load_kg=0.0, increment_kg=increment,
        )
        return base
    if entry.get("power"):
        base.update(prefill_source="power", reason="power_work")
        return base
    if increment <= 0:
        base["reason"] = "no_increment"
        return base
    if essential:
        e1rm_base = entry.get("base_load_kg")
        if e1rm_base is None:
            base["reason"] = "no_catalogue_base"
            return base
        divisor = epley_denominator(reps_low, float(rir or 0))
        load = loads.round_down(float(e1rm_base) / divisor, increment)
        base.update(load_kg=load, prefill_source="catalogue_e1rm")
        base["set_groups"] = shape_from_base(
            groups, e1rm_kg=float(e1rm_base), load_kg=load, increment_kg=increment,
        )
        return base
    held = entry.get("accessory_load_kg")
    if held is None:
        base["reason"] = "no_catalogue_working_load"
        return base
    load = loads.round_down(float(held), increment)
    base.update(load_kg=load, prefill_source="catalogue_double_progression")
    base["set_groups"] = shape_from_base(
        groups, e1rm_kg=None, load_kg=load, increment_kg=increment,
    )
    return base


def dumps(catalogue: Mapping[str, Any]) -> str:
    """Compact JSON, matching how the plan payload is stored."""
    return json.dumps(catalogue, separators=(",", ":"), default=str)

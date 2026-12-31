"""Prescription value objects.

Frozen dataclasses, so a prescription that has been shown to the athlete cannot be edited in
place; a correction is a new prescription with a pointer back (AGENTS.md §3.7).
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class WarmupSet:
    """One ramp set, expressed as a percentage and its rounded load."""
    percent: float
    reps: int
    load_kg: float


@dataclass(frozen=True)
class SetGroup:
    """One planned set group inside an item.

    Straight sets use an empty tuple on the item. A structured item carries an ordered tuple
    of groups, so persistence and workout logging never split the exercise into duplicate item
    rows. Order is the only identity on the wire and in persistence: `role` is an engine
    build-time tag used by the top-set arithmetic and is never serialized or read by analysis
    (DEC-RESOLVER-18).
    """

    role: str
    sets: int
    load_kg: float | None
    reps_low: int
    reps_high: int
    rir_target: int | None
    percent_of_top: float | None = None


def _plan_int(value: Any, field: str, *, where: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{where}: {field} must be an integer from {low} to {high}")
    return value


def group_payload(group: SetGroup, group_index: int) -> dict[str, Any]:
    """Serialize one planned group for the API, persistence and the frozen plan.

    The index is the caller's list position, so the wire states the same order that is read.
    The build-time role and the back-off ratio are deliberately omitted: order is the only
    identity a client, a stored row or an analysis layer sees (DEC-RESOLVER-18).
    """
    return {
        "group_index": group_index,
        "sets": group.sets,
        "load_kg": group.load_kg,
        "reps_low": group.reps_low,
        "reps_high": group.reps_high,
        "rir_target": group.rir_target,
    }


def validate_plan_set_groups(item: Mapping[str, Any], *, where: str = "plan item") -> None:
    """Validate a persisted/started plan item's optional set groups.

    Groups are identified by list order. `group_index` is optional on read, because a legacy
    plan predates it; when present it must restate the list position, so a plan cannot claim
    an order it does not have. No role is stored or required, and a legacy one is ignored
    (DEC-RESOLVER-18). The plan is the execution contract, so group totals must equal
    item.sets and every group must carry a usable load.
    """
    groups = item.get("set_groups") or ()
    if not groups:
        return
    if not isinstance(groups, (list, tuple)):
        raise ValueError(f"{where}: set_groups must be a list")
    total = 0
    for index, group in enumerate(groups):
        group_where = f"{where}.set_groups[{index}]"
        if not isinstance(group, Mapping):
            raise ValueError(f"{group_where} must be an object")
        group_index = group.get("group_index")
        if group_index is not None and (
            isinstance(group_index, bool)
            or not isinstance(group_index, int)
            or group_index != index
        ):
            raise ValueError(
                f"{group_where}: group_index must be {index}; groups are read by list order"
            )
        sets = _plan_int(group.get("sets"), "sets", where=group_where, low=1, high=50)
        total += sets
        _plan_int(group.get("reps_low"), "reps_low", where=group_where, low=1, high=100)
        _plan_int(group.get("reps_high"), "reps_high", where=group_where, low=1, high=100)
        if int(group["reps_low"]) > int(group["reps_high"]):
            raise ValueError(f"{group_where}: reps_low must not exceed reps_high")
        load = group.get("load_kg")
        if isinstance(load, bool) or not isinstance(load, (int, float)):
            raise ValueError(f"{group_where}: load_kg must be a number")
        if not math.isfinite(float(load)) or float(load) < 0:
            raise ValueError(
                f"{group_where}: load_kg must be finite and non-negative"
            )
        rir = group.get("rir_target")
        if rir is not None:
            _plan_int(rir, "rir_target", where=group_where, low=0, high=10)
    expected = _plan_int(item.get("sets"), "sets", where=where, low=0, high=50)
    if total != expected:
        raise ValueError(
            f"{where}: set_groups total {total} must equal item.sets {expected}"
        )


def validate_plan_items(items: Any, *, where: str = "plan") -> None:
    if not isinstance(items, (list, tuple)):
        raise ValueError(f"{where}.items must be a list")
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ValueError(f"{where}.items[{index}] must be an object")
        validate_plan_set_groups(item, where=f"{where}.items[{index}]")


@dataclass(frozen=True)
class VbtTarget:
    """Structured provenance for one issued velocity target.

    The target is conditional on a rep count and, for a fitted or pooled target, on the
    prescribed load and RIR. The calibration id links to the
    append-only vbt_calibration row, so a historical prescription can explain the exact target
    it was issued with even after later recalibration. Values are never reconstructed from a
    current calibration.
    """

    target_mps: float
    low_mps: float | None
    high_mps: float | None
    rep_count: int
    rir_low: int
    rir_high: int
    scope: str
    family: str | None
    n_sets: int
    n_sessions: int
    method_version: str
    calibration_id: str | None = None
    source: str = "computed"
    fit_method: str = "median"
    velocity_slope: float | None = None
    velocity_intercept: float | None = None
    velocity_rir_coef: float | None = None
    velocity_residual_mad: float | None = None
    velocity_rep_coef: float | None = None
    reps_min: int | None = None
    reps_max: int | None = None
    load_min: float | None = None
    load_max: float | None = None
    # Explained variance of the fitted line/pooled model and its descriptive label
    # (`ok`/`weak`); None for a flat median target, which is not a fit. `median_rir_matched`
    # is false when the flat median was drawn outside the target RIR band, so a reader can see
    # the number describes a different effort rather than treating it as an equal target.
    velocity_r2: float | None = None
    fit_quality: str | None = None
    median_rir_matched: bool = True
    # The flat median band at the same rep count and target RIR band, frozen alongside a
    # fitted target. It is the load-agnostic fallback when the actual load lies beyond the
    # fitted range and beyond the bounded extrapolation zone (DEC-VBT-13).
    median_mps: float | None = None
    median_low_mps: float | None = None
    median_high_mps: float | None = None
    # Analysis-only policy frozen with the target so a later settings change cannot move an
    # old set's verdict: extrapolation margin, median fallback margin, band cap, RIR ceiling
    # (DEC-VBT-15). Empty for legacy targets; analysis falls back to the code defaults.
    policy: dict[str, Any] = field(default_factory=dict)
    # The same target frozen for every other rep count the prescription allows, when the
    # calibration measured that rep count separately. A 3-5 prescription would otherwise
    # carry only the rep-3 target, and a 5-rep set would have nothing to be compared with
    # (DEC-VBT-11). Empty for a single-rep prescription.
    per_rep: tuple[dict[str, Any], ...] = ()
    # Rep counts the prescription allows that have no target, with the calibration's reason
    # (too few qualifying sets, sessions or loads). The comparison turns this into a sentence.
    unavailable: tuple[dict[str, Any], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "target_mps": self.target_mps,
            "low_mps": self.low_mps,
            "high_mps": self.high_mps,
            "rep_count": self.rep_count,
            "rir_low": self.rir_low,
            "rir_high": self.rir_high,
            "scope": self.scope,
            "family": self.family,
            "n_sets": self.n_sets,
            "n_sessions": self.n_sessions,
            "method_version": self.method_version,
            "calibration_id": self.calibration_id,
            "source": self.source,
            "fit_method": self.fit_method,
            "velocity_slope": self.velocity_slope,
            "velocity_intercept": self.velocity_intercept,
            "velocity_rir_coef": self.velocity_rir_coef,
            "velocity_residual_mad": self.velocity_residual_mad,
            "velocity_rep_coef": self.velocity_rep_coef,
            "reps_min": self.reps_min,
            "reps_max": self.reps_max,
            "load_min": self.load_min,
            "load_max": self.load_max,
            "velocity_r2": self.velocity_r2,
            "fit_quality": self.fit_quality,
            "median_rir_matched": self.median_rir_matched,
            "median_mps": self.median_mps,
            "median_low_mps": self.median_low_mps,
            "median_high_mps": self.median_high_mps,
            "policy": dict(self.policy),
            "per_rep": [dict(entry) for entry in self.per_rep],
            "unavailable": [dict(entry) for entry in self.unavailable],
        }


@dataclass(frozen=True)
class PrescriptionItem:
    """One prescribed exercise, including its load, effort, and decision provenance."""

    order_index: int
    exercise_id: str
    sets: int
    reps_low: int
    reps_high: int
    load_kg: float | None
    load_basis: str
    rounding_increment_kg: float
    rir_target: int | None
    rest_s: int | None
    essential: bool
    reps_unit: str = "reps"
    rationale_refs: tuple[str, ...] = ()
    substitution_for: str | None = None
    # Set when the engine refused to invent a load. The prescription is then not executable.
    unknown_load_reason: str | None = None
    # VBT target from the per-lift calibration, when one is trustworthy enough to cite.
    # None means "no target", never a guessed velocity (docs/technical/features/VBT-CALIBRATION.md).
    velocity_target: float | None = None
    vbt_basis: str | None = None
    # Structured target provenance; additive to velocity_target/vbt_basis and frozen into
    # plan_json. None means no trustworthy target was issued, never "reconstruct later".
    vbt: VbtTarget | None = None
    # Number of usable sets behind a formula e1RM; None for overrides/fallbacks/accessories.
    e1rm_source_sets: int | None = None
    # Plan-snapshot provenance. These are serialised into plan_json, never prescription_item.
    e1rm_kg: float | None = None
    e1rm_ref: str | None = None
    e1rm_quality: str | None = None
    e1rm_age_days: int | None = None
    # Mean working-set intensity as a fraction of e1RM; None when it cannot be estimated.
    intensity: float | None = None
    # Cumulative load multiplier from e1RM decay, readiness, continuity and deload. Display
    # provenance only; the stored prescription remains the source for the actual load.
    load_factor: float = 1.0
    # Resolved flare policy: hold, reviewed, dose or none. Generation-time only; the stored
    # prescription is the outcome, not this policy (DEC-SPINE-07).
    flare: str = "none"
    # Power work is quality-limited: no RIR target, a stored stop rule (DEC-POWER-02).
    effort_model: str = "rir"
    quality_stop: str | None = None
    # Main-lift ramp sets; empty for accessories and unknown loads.
    warmup: tuple[WarmupSet, ...] = ()
    # Optional top-set/back-off structure. Empty means straight sets.
    set_groups: tuple[SetGroup, ...] = ()


def plan_item_payload(item: PrescriptionItem) -> dict[str, Any]:
    """Serialise one prescribed item into the frozen plan-item JSON shape."""
    return {
        "order_index": item.order_index,
        "exercise_id": item.exercise_id,
        "sets": item.sets,
        "reps_low": item.reps_low,
        "reps_high": item.reps_high,
        "reps_unit": item.reps_unit,
        "load_kg": item.load_kg,
        "load_basis": item.load_basis,
        "rir_target": item.rir_target,
        "effort_model": item.effort_model,
        "quality_stop": item.quality_stop,
        "rest_s": item.rest_s,
        "essential": item.essential,
        "refs": list(item.rationale_refs),
        "rounding_increment_kg": item.rounding_increment_kg,
        "substitution_for": item.substitution_for,
        "vbt_basis": item.vbt_basis,
        "vbt": item.vbt.as_dict() if item.vbt is not None else None,
        "e1rm_source_sets": item.e1rm_source_sets,
        "e1rm_kg": item.e1rm_kg,
        "e1rm_ref": item.e1rm_ref,
        "e1rm_quality": item.e1rm_quality,
        "e1rm_age_days": item.e1rm_age_days,
        "velocity_target": item.velocity_target,
        "unknown_load_reason": item.unknown_load_reason,
        "warmup": [
            {"percent": w.percent, "reps": w.reps, "load_kg": w.load_kg}
            for w in item.warmup
        ],
        "set_groups": [
            group_payload(group, index)
            for index, group in enumerate(item.set_groups)
        ],
    }


@dataclass(frozen=True)
class Prescription:
    """Complete deterministic session prescription and any blocking issues."""

    for_date: str
    session_type: str
    fallback_level: str
    rule_document_version: str
    items: tuple[PrescriptionItem, ...]
    warnings: tuple[str, ...] = ()
    issues: tuple[str, ...] = ()
    calibration_ids: tuple[str, ...] = ()
    notes: Mapping[str, Any] = field(default_factory=dict)
    # Exact load catalogue (issue #137), carried beside the
    # prescription, never inside `notes` (notes serialise into
    # the plan JSON; the catalogue is stored separately in
    # `ios_issued_plan.load_catalogue_json`).
    # `catalogue_via_resolver` marks that the Rust resolver was
    # asked for the catalogue in the same call: the iOS worker
    # then stores `load_catalogue` (or nothing, on the typed
    # `load_catalogue_error`) and never falls back to the
    # Python v1 builder. Flag-off builds leave all three unset
    # and the worker builds v1 as before.
    load_catalogue: Mapping[str, Any] | None = None
    load_catalogue_error: Mapping[str, Any] | None = None
    catalogue_via_resolver: bool = False

    @property
    def decisions(self) -> Mapping[str, Any]:
        """The machine-readable decisions, separate from display prose."""
        from strength_coach.prescribe.decisions import decision_payload

        return decision_payload(self)

    @property
    def executable(self) -> bool:
        """V0-SCOPE §4.4: every load is real, rounded, and inside its RIR window."""
        return not self.issues and all(
            item.load_kg is not None and item.unknown_load_reason is None for item in self.items
        )

    @property
    def constraint_vetoes(self) -> tuple[str, ...]:
        """The exercise ids a stored constraint refused, read back out of `issues`.

        Derived rather than stored: the issue list is already the one place a veto is
        recorded, and a second field could disagree with it (DEC-STATE-04).
        """
        prefix = "CONSTRAINT_VETO:"
        return tuple(
            issue[len(prefix):].split(":", 1)[0]
            for issue in self.issues
            if issue.startswith(prefix)
        )

    def item(self, order_index: int) -> PrescriptionItem:
        """Return the item at its zero-based position in the prescribed session."""
        return self.items[order_index]

    def as_rows(self) -> list[dict]:
        """Flat rows, shaped for the prescription_item table."""
        return [
            {
                "order_index": item.order_index,
                "exercise_id": item.exercise_id,
                "sets": item.sets,
                "reps_low": item.reps_low,
                "reps_high": item.reps_high,
                "load_kg": item.load_kg,
                "load_basis": item.load_basis,
                "rounding_increment": item.rounding_increment_kg,
                "rir_target": item.rir_target,
                "effort_model": item.effort_model,
                "quality_stop": item.quality_stop,
                "rest_s": item.rest_s,
                "essential": item.essential,
                "rationale_refs": list(item.rationale_refs),
                "substitution_for": item.substitution_for,
                "velocity_target": item.velocity_target,
                "vbt_basis": item.vbt_basis,
                "e1rm_source_sets": item.e1rm_source_sets,
                "warmup": [
                    {"percent": w.percent, "reps": w.reps, "load_kg": w.load_kg}
                    for w in item.warmup
                ],
                **(
                    {
                        "set_groups": [
                            group_payload(group, index)
                            for index, group in enumerate(item.set_groups)
                        ]
                    }
                    if item.set_groups
                    else {}
                ),
            }
            for item in self.items
        ]

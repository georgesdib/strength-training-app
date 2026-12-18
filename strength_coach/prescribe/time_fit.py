"""Fit a prescription to the athlete's required maximum session time.

MOD-TIME-001 is the automatic counterpart to the explicit minimum-session mode. It
removes non-essential accessory work first, then reduces essential/main-lift sets to a
floor. It never changes load, RIR, reps, rest or exercise identity, and it never removes
an essential exercise. The estimate is a planning target, not a measured duration.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any

from strength_coach.prescribe.minimum_session import (
    MinimumSessionConfig,
    estimate_minutes,
)
from strength_coach.prescribe.models import PrescriptionItem
from strength_coach.store import queries

MODIFIER = "MOD-TIME-001"


class SessionTargetRequired(ValueError):
    """The effective athlete profile has no maximum session time."""

    code = "input.session_target"

    def __init__(self, for_date: str) -> None:
        self.for_date = str(for_date)
        super().__init__(
            "max_session_minutes is required before building a prescription; "
            "set Max session minutes in Athlete → Profile"
        )


def required_target(conn, for_date: str) -> int:
    """Return the required positive profile target for one date.

    A missing profile, a NULL value and a non-positive value all fail. There is no
    implicit fallback: the athlete must choose the ceiling.
    """
    return _target_from_profile(
        queries.athlete_profile(conn, as_of=for_date) or {}, for_date,
    )


def _target_from_profile(profile: Mapping[str, Any], for_date: str) -> int:
    """The required positive target from one profile row; no implicit fallback."""
    value = profile.get("max_session_minutes")
    if value is None:
        raise SessionTargetRequired(str(for_date))
    try:
        minutes = int(value)
    except (TypeError, ValueError) as exc:
        raise SessionTargetRequired(str(for_date)) from exc
    if minutes <= 0:
        raise SessionTargetRequired(str(for_date))
    return minutes


def required_target_from_store(store, for_date: str) -> int:
    """The required positive profile target, read through the view."""
    return _target_from_profile(store.athlete_profile(as_of=for_date) or {}, for_date)


def _change(item: PrescriptionItem, sets: int) -> PrescriptionItem:
    return replace(
        item,
        sets=int(sets),
        rationale_refs=tuple(item.rationale_refs) + (MODIFIER,),
    )


def _note(
    *,
    target_minutes: int,
    before: float,
    after: float,
    status: str,
    reason: str,
    applied: bool,
    trimmed_accessory_sets: int,
    trimmed_essential_sets: int,
    removed_exercises: list[str],
    items: tuple[PrescriptionItem, ...],
) -> dict[str, Any]:
    """
    Build the time-fit note for the prescription.

    Trimming and reaching the target are separate answers: a partial fit reports that sets were
    removed and that the session is still over target.
    """
    return {
        "target_minutes": int(target_minutes),
        "before_minutes": before,
        "after_minutes": after,
        # Two different questions, answered separately: did any trimming happen, and did the
        # session reach its target? A partial fit answers yes then no.
        "applied": bool(applied),
        "target_met": status != "unavailable" and after <= target_minutes,
        "status": status,
        "reason": reason,
        "removed_sets": int(trimmed_accessory_sets + trimmed_essential_sets),
        "trimmed_accessory_sets": int(trimmed_accessory_sets),
        "trimmed_essential_sets": int(trimmed_essential_sets),
        "removed_exercises": list(removed_exercises),
        "main_lifts_preserved": True,
        "main_lift_sets_reduced": bool(trimmed_essential_sets),
        "items": items,
    }


def apply(
    items: Iterable[PrescriptionItem],
    *,
    target_minutes: int,
    config: MinimumSessionConfig | None = None,
) -> dict[str, Any]:
    """Return items fitted to target_minutes and a provenance note.

    Reduction order: accessory sets, accessory exercises, then essential/main-lift sets
    down to the configured floor. It never adds work or removes an essential item.
    """
    if (
        not isinstance(target_minutes, int)
        or isinstance(target_minutes, bool)
        or target_minutes <= 0
    ):
        raise ValueError("target_minutes must be a positive integer")
    cfg = config if config is not None else MinimumSessionConfig.load()
    current = list(items)
    before = estimate_minutes(current, cfg)
    for item in current:
        if item.load_kg is None or item.unknown_load_reason:
            reason = f"{item.exercise_id} has no executable load"
            return _note(
                target_minutes=target_minutes, before=before, after=before,
                status="unavailable", reason=reason, applied=False,
                trimmed_accessory_sets=0, trimmed_essential_sets=0,
                removed_exercises=[], items=tuple(current),
            )
    if before <= target_minutes:
        reason = f"estimated {before:g} min is already within {target_minutes} min"
        return _note(
            target_minutes=target_minutes, before=before, after=before,
            status="already_within", reason=reason, applied=False,
            trimmed_accessory_sets=0, trimmed_essential_sets=0,
            removed_exercises=[], items=tuple(current),
        )

    after = list(current)
    trimmed_accessory_sets = 0
    trimmed_essential_sets = 0
    removed_exercises: list[str] = []

    def estimate() -> float:
        return estimate_minutes(after, cfg)

    # Accessory sets first, from the end of the template backwards.
    for index in range(len(after) - 1, -1, -1):
        if estimate() <= target_minutes:
            break
        item = after[index]
        if item.essential:
            continue
        while item.sets > cfg.accessory_floor_sets and estimate() > target_minutes:
            item = _change(item, item.sets - 1)
            after[index] = item
            trimmed_accessory_sets += 1

    # Then remove non-essential accessory exercises, never the last remaining item.
    index = len(after) - 1
    while index >= 0 and estimate() > target_minutes:
        item = after[index]
        if not item.essential and len(after) > 1:
            removed_exercises.append(item.exercise_id)
            trimmed_accessory_sets += int(item.sets)
            del after[index]
        index -= 1

    # Finally reduce essential/main-lift sets, never removing the exercise.
    for index in range(len(after) - 1, -1, -1):
        if estimate() <= target_minutes:
            break
        item = after[index]
        if not item.essential:
            continue
        while item.sets > cfg.main_lift_floor_sets and estimate() > target_minutes:
            item = _change(item, item.sets - 1)
            after[index] = item
            trimmed_essential_sets += 1

    final = estimate()
    if final <= target_minutes:
        status = "applied"
        applied = True
        reason = f"estimated {before:g} -> {final:g} min; target {target_minutes} min"
    else:
        status = "partial"
        # Trimming did happen; the target simply could not be reached at the floors.
        applied = True
        reason = f"floors reached at an estimated {final:g} min; target {target_minutes} min"
    return _note(
        target_minutes=target_minutes, before=before, after=final,
        status=status, reason=reason, applied=applied,
        trimmed_accessory_sets=trimmed_accessory_sets,
        trimmed_essential_sets=trimmed_essential_sets,
        removed_exercises=removed_exercises, items=tuple(after),
    )

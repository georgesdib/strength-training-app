"""Web-side amendment of a live iOS issued plan into a replacement issuance."""

from __future__ import annotations

import copy
import json
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from strength_coach import plan_validity
from strength_coach.domain.athlete_state import suitability_values
from strength_coach.domain.plan_identity import item_identity
from strength_coach.prescribe import constraints as constraints_mod
from strength_coach.prescribe import engine as prescribe_engine
from strength_coach.prescribe import minimum_session as minimum_session_mod
from strength_coach.prescribe import rust_prescriber, warmup
from strength_coach.prescribe.models import (
    PrescriptionItem,
    SetGroup,
    plan_item_payload,
    validate_plan_items,
)
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.store import ios_workflow, queries
from strength_coach.utils import exercises

LOGGER = logging.getLogger(__name__)

OPERATION_TYPES = ("edit", "substitute", "add")


class PlanAmendmentError(Exception):
    """A refused plan amendment with the browser-safe status, message and code."""

    def __init__(self, status: int, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


@dataclass(frozen=True)
class PreparedAmendment:
    """Validated candidate plan plus the facts needed to issue it or preview it."""

    row: dict[str, Any]
    plan: dict[str, Any]
    changes: list[dict[str, Any]]
    warnings: list[str]
    amended_at: str


def _int_field(value: Any, name: str, low: int, high: int) -> int:
    """Validate one whole-number editable field and return it as an int."""
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(float(value)) or int(value) != value):
        raise PlanAmendmentError(
            400, f"{name} must be a whole number", code="validation_failed"
        )
    result = int(value)
    if not low <= result <= high:
        raise PlanAmendmentError(
            400, f"{name} must be from {low} to {high}", code="validation_failed"
        )
    return result


def _load_field(value: Any, name: str, *, allow_none: bool) -> float | None:
    """Validate a load field, preserving null only where the caller permits it."""
    if value is None:
        if allow_none:
            return None
        raise PlanAmendmentError(
            400, f"{name} must be a number", code="validation_failed"
        )
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(float(value)) or float(value) < 0):
        raise PlanAmendmentError(
            400, f"{name} must be finite and non-negative", code="validation_failed"
        )
    return float(value)


def _rir_field(value: Any, name: str) -> int | None:
    """Validate an optional RIR target."""
    if value is None:
        return None
    return _int_field(value, name, 0, 10)


def _refresh_item_warmup(item: dict[str, Any]) -> None:
    """Recompute ramp loads from the amended item using the shared warm-up builder."""
    increment_raw = item.get("rounding_increment_kg")
    if isinstance(increment_raw, bool) or not isinstance(increment_raw, (int, float)):
        return
    increment = float(increment_raw)
    if not math.isfinite(increment) or increment <= 0:
        return
    groups_raw = item.get("set_groups") or []
    groups = tuple(
        SetGroup(
            role="",
            sets=int(group["sets"]),
            load_kg=float(group["load_kg"]),
            reps_low=int(group["reps_low"]),
            reps_high=int(group["reps_high"]),
            rir_target=(
                int(group["rir_target"])
                if isinstance(group.get("rir_target"), (int, float))
                and not isinstance(group.get("rir_target"), bool) else None
            ),
        )
        for group in groups_raw
        if isinstance(group, Mapping) and group.get("load_kg") is not None
    )
    load_raw = item.get("load_kg")
    load_kg = (
        float(load_raw)
        if isinstance(load_raw, (int, float)) and not isinstance(load_raw, bool) else None
    )
    rir_raw = item.get("rir_target")
    rir_target = (
        int(rir_raw)
        if isinstance(rir_raw, (int, float)) and not isinstance(rir_raw, bool) else None
    )
    rest_raw = item.get("rest_s")
    rest_s = (
        int(rest_raw)
        if isinstance(rest_raw, (int, float)) and not isinstance(rest_raw, bool) else None
    )
    model = PrescriptionItem(
        order_index=int(item.get("order_index") or 0),
        exercise_id=str(item.get("exercise_id") or ""),
        sets=int(item.get("sets") or 0),
        reps_low=int(item.get("reps_low") or 0),
        reps_high=int(item.get("reps_high") or 0),
        load_kg=load_kg,
        load_basis=str(item.get("load_basis") or ""),
        rounding_increment_kg=increment,
        rir_target=rir_target,
        rest_s=rest_s,
        essential=bool(item.get("essential")),
        set_groups=groups,
    )
    ramps = warmup.for_item(model)
    item["warmup"] = [
        {"percent": ramp.percent, "reps": ramp.reps, "load_kg": ramp.load_kg}
        for ramp in ramps
    ]


def _refresh_warmups(conn, for_date: str, items: list[dict[str, Any]]) -> None:
    """Rebuild the ramps of edited items: from the core when it is on, else here."""
    if not items:
        return
    if not ResolverSettings.load(conn, for_date).rust_enabled:
        for item in items:
            _refresh_item_warmup(item)
        return
    from strength_coach.prescribe.resolver import ResolverBuildError

    try:
        warmups = rust_prescriber.plan_item_warmups(conn, for_date=for_date, items=items)
    except ResolverBuildError as exc:
        raise PlanAmendmentError(409, str(exc), code="rust_warmups_failed") from exc
    for item, ramp in zip(items, warmups, strict=True):
        item["warmup"] = ramp


def _load_effect_changed(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Whether a plan item change invalidates a frozen VBT target."""
    keys = ("sets", "load_kg", "reps_low", "reps_high", "rir_target", "set_groups")
    return any(
        json.dumps(before.get(key), sort_keys=True, default=str)
        != json.dumps(after.get(key), sort_keys=True, default=str)
        for key in keys
    )


def _core_review(
    conn, for_date: str, items: list[dict[str, Any]]
) -> Mapping[str, Any] | None:
    """The core's verdict and figures for the amended plan; None when it is off."""
    if not ResolverSettings.load(conn, for_date).rust_enabled:
        return None
    from strength_coach.prescribe.resolver import ResolverBuildError

    try:
        return rust_prescriber.plan_review(conn, for_date=for_date, items=items)
    except ResolverBuildError as exc:
        raise PlanAmendmentError(409, str(exc), code="rust_review_failed") from exc


def _vetoed_exercises(
    conn, for_date: str, items: list[dict[str, Any]], review: Mapping[str, Any] | None
) -> list[str]:
    """Exercises a recorded constraint forbids: the core's answer when it is on."""
    if review is not None:
        return sorted({str(veto["exercise_id"]) for veto in review["vetoes"]})
    final_exercises = sorted({
        str(item.get("exercise_id")) for item in items if item.get("exercise_id")
    })
    report = constraints_mod.evaluate(conn, final_exercises, as_of=for_date)
    return sorted({exercise for exercise, _reason in report.vetoes})


def _update_session_time(
    notes: dict[str, Any],
    items: list[dict[str, Any]],
    review: Mapping[str, Any] | None = None,
) -> None:
    """Refresh the planning minute estimate after a sets or warm-up change."""
    session_time = notes.get("session_time")
    if not isinstance(session_time, dict):
        return
    if review is not None:
        estimated = review["session_minutes"]
    else:
        try:
            estimated = minimum_session_mod.estimate_minutes(items)
        except (TypeError, ValueError):
            return
    session_time["estimated_minutes"] = estimated
    planned = session_time.get("planned_minutes")
    if isinstance(planned, (int, float)) and not isinstance(planned, bool):
        session_time["over_planned"] = estimated > float(planned)


def _update_top_set_note(plan: dict[str, Any], items: list[dict[str, Any]]) -> None:
    """Keep the frozen top-set/back-off numeric summary aligned with edited groups."""
    top_set = plan.get("top_set")
    if not isinstance(top_set, dict) or top_set.get("status") != "applied":
        return
    structured = [
        item for item in items
        if isinstance(item.get("set_groups"), list) and item.get("set_groups")
    ]
    if len(structured) != 1:
        return
    groups = structured[0]["set_groups"]
    if not groups:
        return
    top_set["top_set_load_kg"] = groups[0].get("load_kg")
    top_set["top_set_rir"] = groups[0].get("rir_target")
    top_set["backoff_load_kg"] = groups[-1].get("load_kg")


def _validate_exercise(value: Any) -> str:
    """Validate one taxonomy exercise id for a substitution or addition."""
    if not isinstance(value, str) or not value.strip():
        raise PlanAmendmentError(400, "exercise_id is required", code="validation_failed")
    exercise_id = value.strip()
    if exercise_id not in exercises.taxonomy().entities:
        raise PlanAmendmentError(
            400, f"unknown exercise: {exercise_id}", code="validation_failed"
        )
    return exercise_id


def _deload_identity(plan: Mapping[str, Any]) -> str:
    """What a plan's deload changes about loads, for comparing two plans."""
    notes = plan.get("notes")
    note = notes.get("deload") if isinstance(notes, Mapping) else None
    if not isinstance(note, Mapping):
        return "none"
    snapshot = plan.get("generated_session")
    rust = snapshot.get("rust") if isinstance(snapshot, Mapping) else None
    diagnostics = rust.get("diagnostics") if isinstance(rust, Mapping) else None
    outcome = diagnostics.get("deload") if isinstance(diagnostics, Mapping) else None
    exercise_ids = outcome.get("exercise_ids") if isinstance(outcome, Mapping) else None
    return json.dumps(
        [note.get("scope"), note.get("load_multiplier"), sorted(exercise_ids or [])]
    )


def _reusable_load_catalogue(
    conn, *, for_date: str, session_type: str, plan: Mapping[str, Any],
) -> str | None:
    """A previously built catalogue for the same date/session, when one exists.

    Building the full offline-substitution catalogue is the 02:00 worker's expensive step. Web
    generation/amendment must stay interactive, so it reuses a matching catalogue rather than
    rebuilding it synchronously; the phone still solves server-side when none is shipped. A
    catalogue built under a different deload state carries other loads and is not reused.
    """
    rows = conn.execute(
        "SELECT load_catalogue_json, plan_json FROM ios_issued_plan "
        "WHERE for_date = ? AND session_type = ? AND load_catalogue_json IS NOT NULL "
        "ORDER BY created_at DESC",
        (for_date, session_type),
    ).fetchall()
    wanted = _deload_identity(plan)
    for row in rows:
        if _deload_identity(json.loads(str(row["plan_json"] or "{}"))) == wanted:
            return str(row["load_catalogue_json"])
    return None


def _reject_unknown(raw: Mapping[str, Any], allowed: set[str], *, op: str) -> None:
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise PlanAmendmentError(
            400, f"{op}: unknown field(s): " + ", ".join(unknown),
            code="validation_failed",
        )


def _resolve_target(
    items: list[dict[str, Any]], raw: Mapping[str, Any], *, key: str = "plan_item_index",
) -> tuple[int, int, dict[str, Any]]:
    """Resolve an operation target by stable plan identity (with legacy list-index fallback)."""
    if raw.get(key) is not None:
        identity = _int_field(raw.get(key), key, 0, 10**9)
        for position, item in enumerate(items):
            if item_identity(item, position) == identity:
                return position, identity, item
        raise PlanAmendmentError(
            400, f"{key} does not name a plan item", code="validation_failed",
        )
    if key == "plan_item_index" and raw.get("item_index") is not None:
        position = _int_field(raw.get("item_index"), "item_index", 0, len(items) - 1)
        return position, item_identity(items[position], position), items[position]
    if key != "plan_item_index" and raw.get("after_item_index") is not None:
        position = _int_field(raw.get("after_item_index"), "after_item_index", 0, len(items) - 1)
        return position, item_identity(items[position], position), items[position]
    raise PlanAmendmentError(400, f"{key} is required", code="validation_failed")


def _build_replacement_item(
    conn,
    *,
    for_date: str,
    session_type: str,
    exercise_id: str,
    sets: int,
    reps_low: int,
    reps_high: int,
    rir_target: int | None,
    rest_s: int | None,
    essential: bool,
    order_index: int,
    groups: list[Mapping[str, Any]],
    substitution_for: str | None,
    plan: Mapping[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Resolve a substituted/added exercise through the shared prescription solver.

    With the Rust resolver flag on, a forced-resolution failure (an
    ineligible pick, a missing/failing CLI, invalid output) is a
    refusal, never a Python fallback; it surfaces as a browser-safe
    amendment error carrying the resolver's message.
    """
    from strength_coach.prescribe.resolver import ResolverBuildError

    try:
        solved, warnings, _vbt_note = prescribe_engine.resolve_replacement(
            conn,
            for_date=for_date,
            session_type=session_type,
            exercise_id=exercise_id,
            sets=sets,
            reps_low=reps_low,
            reps_high=reps_high,
            rir_target=rir_target,
            rest_s=rest_s,
            essential=essential,
            order_index=order_index,
            plan=plan,
            groups=groups,
        )
    except ResolverBuildError as exc:
        raise PlanAmendmentError(
            409, str(exc), code="rust_substitution_failed"
        ) from exc
    payload = plan_item_payload(solved)
    payload["substitution_for"] = substitution_for
    # Flag-on the payload already carries the core's groups, loads and warm-ups.
    if groups and not ResolverSettings.load(conn, for_date).rust_enabled:
        shaped = prescribe_engine.replacement_set_groups(
            conn, for_date=for_date, solved=solved, groups=groups,
        )
        if sum(int(group.get("sets") or 0) for group in shaped) == int(solved.sets):
            payload["set_groups"] = shaped
            payload["sets"] = sum(int(group.get("sets") or 0) for group in shaped)
            last = shaped[-1]
            payload["reps_low"] = last.get("reps_low")
            payload["reps_high"] = last.get("reps_high")
            payload["load_kg"] = last.get("load_kg")
            payload["rir_target"] = last.get("rir_target")
            payload["unknown_load_reason"] = None
            _refresh_item_warmup(payload)
        else:
            warnings = list(warnings) + [
                "set-group shape was dropped because the replacement set count changed"
            ]
            payload["set_groups"] = []
    return payload, list(warnings)


def _apply_item_edit(
    before: dict[str, Any], raw_edit: Mapping[str, Any], index: int,
) -> tuple[dict[str, Any] | None, list[str], bool]:
    """Apply the existing numeric/set-group edit fields to one copied item."""
    after = copy.deepcopy(before)
    cleared: list[str] = []
    if before.get("set_groups"):
        groups_raw = raw_edit.get("set_groups")
        if not isinstance(groups_raw, list) or not groups_raw:
            raise PlanAmendmentError(
                400, "set_groups is required for a structured item",
                code="validation_failed",
            )
        new_groups: list[dict[str, Any]] = []
        for group_index, raw_group in enumerate(groups_raw):
            if not isinstance(raw_group, Mapping):
                raise PlanAmendmentError(
                    400, "each set group must be an object", code="validation_failed",
                )
            if raw_group.get("group_index") is not None:
                declared = _int_field(
                    raw_group.get("group_index"), "group_index", 0, 100,
                )
                if declared != group_index:
                    raise PlanAmendmentError(
                        400, "group_index must restate list order", code="validation_failed",
                    )
            sets = _int_field(raw_group.get("sets"), "sets", 1, 50)
            reps_low = _int_field(raw_group.get("reps_low"), "reps_low", 1, 100)
            reps_high = _int_field(raw_group.get("reps_high"), "reps_high", 1, 100)
            if reps_low > reps_high:
                raise PlanAmendmentError(
                    400, "reps_low must not exceed reps_high", code="validation_failed",
                )
            old_groups_raw = before.get("set_groups")
            old_groups: list[Any] = (
                old_groups_raw if isinstance(old_groups_raw, list) else []
            )
            if raw_group.get("load_kg") is None and group_index < len(old_groups):
                old_group = old_groups[group_index]
                old_load = old_group.get("load_kg") if isinstance(old_group, Mapping) else None
                group_load = _load_field(
                    old_load, "load_kg", allow_none=False,
                )
            else:
                group_load = _load_field(
                    raw_group.get("load_kg"), "load_kg", allow_none=False,
                )
            new_groups.append({
                "group_index": group_index,
                "sets": sets,
                "load_kg": group_load,
                "reps_low": reps_low,
                "reps_high": reps_high,
                "rir_target": _rir_field(raw_group.get("rir_target"), "rir_target"),
            })
        after["set_groups"] = new_groups
        last = new_groups[-1]
        after["sets"] = sum(int(group["sets"]) for group in new_groups)
        after["reps_low"] = last["reps_low"]
        after["reps_high"] = last["reps_high"]
        after["load_kg"] = last["load_kg"]
        after["rir_target"] = last["rir_target"]
        after["unknown_load_reason"] = None
    else:
        if raw_edit.get("set_groups") not in (None, [], ()):
            raise PlanAmendmentError(
                400, "set_groups cannot be added to a straight-set item",
                code="validation_failed",
            )
        if "sets" in raw_edit:
            after["sets"] = _int_field(raw_edit.get("sets"), "sets", 1, 50)
        if "reps_low" in raw_edit:
            after["reps_low"] = _int_field(raw_edit.get("reps_low"), "reps_low", 1, 100)
        if "reps_high" in raw_edit:
            after["reps_high"] = _int_field(raw_edit.get("reps_high"), "reps_high", 1, 100)
        if int(after.get("reps_low") or 0) > int(after.get("reps_high") or 0):
            raise PlanAmendmentError(
                400, "reps_low must not exceed reps_high", code="validation_failed",
            )
        if "load_kg" in raw_edit:
            load = _load_field(raw_edit.get("load_kg"), "load_kg", allow_none=True)
            after["load_kg"] = load
            if load is None:
                if not after.get("unknown_load_reason"):
                    after["unknown_load_reason"] = "load unresolved by web amendment"
            else:
                after["unknown_load_reason"] = None
        if "rir_target" in raw_edit:
            after["rir_target"] = _rir_field(raw_edit.get("rir_target"), "rir_target")
    if json.dumps(after, sort_keys=True, default=str) == json.dumps(
            before, sort_keys=True, default=str):
        return None, cleared, False
    if _load_effect_changed(before, after):
        for key in ("vbt", "velocity_target", "vbt_basis"):
            if after.get(key) is not None:
                after[key] = None
                cleared.append(str(after.get("exercise_id") or index))
    return after, cleared, True


def _load_plan_for_amendment(
    conn, issued_plan_id: str,
) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Load a live ready plan row and its parsed JSON, or raise a browser-safe error."""
    row = conn.execute(
        "SELECT * FROM ios_issued_plan WHERE issued_plan_id = ?",
        (issued_plan_id,),
    ).fetchone()
    if row is None:
        raise PlanAmendmentError(404, "issued plan not found", code="plan_not_found")
    row_dict = dict(row)
    if row_dict["superseded_at"] is not None:
        raise PlanAmendmentError(
            410, "a newer issued plan replaced this one", code="plan_superseded"
        )
    if row_dict["consumed_at"] is not None:
        raise PlanAmendmentError(
            410, "issued plan has already been used", code="plan_consumed"
        )
    if str(row_dict["status"]) != "ready" or not row_dict["plan_json"]:
        raise PlanAmendmentError(409, "the plan is not ready to amend", code="plan_not_ready")
    now_iso = ios_workflow.now_iso()
    if row_dict["plan_expires_at"] is not None and str(row_dict["plan_expires_at"]) <= now_iso:
        raise PlanAmendmentError(410, "issued plan has expired", code="plan_expired")
    if not plan_validity.row_is_valid(conn, row_dict):
        raise PlanAmendmentError(
            409, "settings changed since this plan was issued; request a new plan",
            code="plan_invalidated",
        )
    try:
        plan = json.loads(str(row_dict["plan_json"]))
    except (TypeError, ValueError) as exc:
        raise PlanAmendmentError(
            400, "stored plan is not valid JSON", code="validation_failed"
        ) from exc
    if not isinstance(plan, dict) or not isinstance(plan.get("items"), list):
        raise PlanAmendmentError(400, "stored plan has no items", code="validation_failed")
    items = [item for item in plan["items"] if isinstance(item, dict)]
    if len(items) != len(plan["items"]):
        raise PlanAmendmentError(400, "stored plan has an invalid item", code="validation_failed")
    return row_dict, plan, now_iso


def _prepare_amendment(
    conn, *, issued_plan_id: str, operations: list[Any],
) -> PreparedAmendment:
    """Apply operations to a live plan and return a validated candidate without issuing."""
    row, plan, now_iso = _load_plan_for_amendment(conn, issued_plan_id)
    items = [dict(item) for item in plan["items"]]
    changes: list[dict[str, Any]] = []
    changed_exercises: list[str] = []
    cleared_vbt: list[str] = []
    resolver_warnings: list[str] = []
    touched_identities: set[int] = set()
    for raw_operation in operations:
        if not isinstance(raw_operation, Mapping):
            raise PlanAmendmentError(
                400, "each operation must be an object", code="validation_failed",
            )
        op = str(raw_operation.get("op") or "edit")
        if op not in OPERATION_TYPES:
            allowed_ops = ", ".join(OPERATION_TYPES)
            raise PlanAmendmentError(
                400, f"op must be one of {allowed_ops}",
                code="validation_failed",
            )
        if op == "edit":
            _reject_unknown(raw_operation, {
                "op", "plan_item_index", "item_index", "exercise_id",
                "sets", "reps_low", "reps_high", "load_kg", "rir_target", "set_groups",
            }, op=op)
            position, identity, before = _resolve_target(items, raw_operation)
            if ("exercise_id" in raw_operation
                    and str(raw_operation["exercise_id"]) != str(before.get("exercise_id"))):
                raise PlanAmendmentError(
                    400, "plan_item_index does not match exercise_id",
                    code="validation_failed",
                )
            after, cleared, changed = _apply_item_edit(before, raw_operation, position)
            if changed and after is not None:
                items[position] = after
                touched_identities.add(identity)
                changed_exercises.append(str(after.get("exercise_id") or identity))
                changes.append({
                    "kind": "edit",
                    "plan_item_index": identity,
                    "exercise_id": str(after.get("exercise_id") or ""),
                })
                cleared_vbt.extend(cleared)
        elif op == "substitute":
            _reject_unknown(raw_operation, {
                "op", "plan_item_index", "item_index", "exercise_id",
            }, op=op)
            position, identity, before = _resolve_target(items, raw_operation)
            exercise_id = _validate_exercise(raw_operation.get("exercise_id"))
            old_exercise = str(before.get("exercise_id") or "")
            if old_exercise == exercise_id:
                raise PlanAmendmentError(
                    400, "a substitution must name a different exercise",
                    code="validation_failed",
                )
            replacement, warnings = _build_replacement_item(
                conn,
                for_date=str(row["for_date"]),
                session_type=str(plan.get("session_type") or row["session_type"] or ""),
                exercise_id=exercise_id,
                sets=int(before.get("sets") or 1),
                reps_low=int(before.get("reps_low") or 1),
                reps_high=int(before.get("reps_high") or before.get("reps_low") or 1),
                rir_target=_rir_field(before.get("rir_target"), "rir_target"),
                rest_s=before.get("rest_s") if isinstance(before.get("rest_s"), int) else None,
                essential=bool(before.get("essential")),
                order_index=identity,
                groups=list(before.get("set_groups") or []),
                substitution_for=old_exercise,
                plan=plan,
            )
            items[position] = replacement
            touched_identities.add(identity)
            changed_exercises.append(exercise_id)
            changes.append({
                "kind": "substitution",
                "plan_item_index": identity,
                "from_exercise": old_exercise,
                "to_exercise": exercise_id,
            })
            resolver_warnings.extend(warnings)
        else:
            _reject_unknown(raw_operation, {
                "op", "after_plan_item_index", "after_item_index", "exercise_id",
                "sets", "reps_low", "reps_high", "rir_target", "rest_s",
            }, op=op)
            anchor_position, anchor_identity, anchor = _resolve_target(
                items, raw_operation, key="after_plan_item_index",
            )
            exercise_id = _validate_exercise(raw_operation.get("exercise_id"))
            sets = _int_field(raw_operation.get("sets", 1), "sets", 1, 50)
            reps_low = _int_field(raw_operation.get("reps_low", 1), "reps_low", 1, 100)
            reps_high = _int_field(
                raw_operation.get("reps_high", reps_low), "reps_high", 1, 100,
            )
            if reps_low > reps_high:
                raise PlanAmendmentError(
                    400, "reps_low must not exceed reps_high", code="validation_failed",
                )
            rest_value = raw_operation.get("rest_s", anchor.get("rest_s"))
            rest_s = (
                _int_field(rest_value, "rest_s", 0, 3600)
                if rest_value is not None else None
            )
            identity = max(
                (item_identity(item, position) for position, item in enumerate(items)),
                default=-1,
            ) + 1
            replacement, warnings = _build_replacement_item(
                conn,
                for_date=str(row["for_date"]),
                session_type=str(plan.get("session_type") or row["session_type"] or ""),
                exercise_id=exercise_id,
                sets=sets,
                reps_low=reps_low,
                reps_high=reps_high,
                rir_target=_rir_field(raw_operation.get("rir_target"), "rir_target"),
                rest_s=rest_s,
                essential=False,
                order_index=identity,
                groups=[],
                substitution_for=None,
                plan=plan,
            )
            items.insert(anchor_position + 1, replacement)
            touched_identities.add(identity)
            changed_exercises.append(exercise_id)
            changes.append({
                "kind": "addition",
                "plan_item_index": identity,
                "after_plan_item_index": anchor_identity,
                "exercise_id": exercise_id,
            })
            resolver_warnings.extend(warnings)
    if not changes:
        raise PlanAmendmentError(400, "no changes to amend", code="no_changes")
    identities = [item_identity(item, position) for position, item in enumerate(items)]
    if len(identities) != len(set(identities)):
        raise PlanAmendmentError(
            400, "plan item identities must be unique", code="validation_failed"
        )
    try:
        validate_plan_items(items)
    except ValueError as exc:
        raise PlanAmendmentError(400, str(exc), code="validation_failed") from exc
    _refresh_warmups(conn, str(row["for_date"]), [
        item for position, item in enumerate(items)
        if item_identity(item, position) in touched_identities
    ])
    review = _core_review(conn, str(row["for_date"]), items)
    refused = _vetoed_exercises(conn, str(row["for_date"]), items, review)
    if refused:
        raise PlanAmendmentError(
            400, "a recorded constraint blocks this session: " + ", ".join(refused),
            code="constraint_veto",
        )
    if review is not None:
        for position, item in enumerate(items):
            if item_identity(item, position) in touched_identities and "intensity" in item:
                item["intensity"] = review["intensities"][position]
    plan["items"] = items
    issues = plan.get("issues") if isinstance(plan.get("issues"), list) else []
    plan["executable"] = not issues and all(
        item.get("load_kg") is not None and item.get("unknown_load_reason") is None
        for item in items
    )
    notes_raw = plan.get("notes")
    notes: dict[str, Any] = notes_raw if isinstance(notes_raw, dict) else {}
    plan["notes"] = notes
    _update_session_time(notes, items, review)
    _update_top_set_note(plan, items)
    notes["amendment"] = {
        "amended_at": now_iso,
        "amended_from_issued_plan_id": row["issued_plan_id"],
        "changed_items": changed_exercises,
        "changes": changes,
    }
    warnings = list(plan.get("warnings") or [])
    warnings.append(
        "Amended on the web from issued plan " + str(row["issued_plan_id"])[:8] + "."
    )
    if resolver_warnings:
        warnings.extend(str(warning) for warning in resolver_warnings)
    if cleared_vbt:
        warnings.append(
            "Removed stale VBT targets for " + ", ".join(sorted(set(cleared_vbt))) + "."
        )
    plan["warnings"] = warnings
    return PreparedAmendment(
        row=row, plan=plan, changes=changes, warnings=warnings, amended_at=now_iso,
    )


def preview_amendment(conn, *, issued_plan_id: str, operations: list[Any]) -> dict[str, Any]:
    """Validate operations and return the candidate plan without issuing or mutating state."""
    prepared = _prepare_amendment(
        conn, issued_plan_id=issued_plan_id, operations=operations,
    )
    return {
        "issued_plan_id": str(prepared.row["issued_plan_id"]),
        "changes": prepared.changes,
        "warnings": prepared.warnings,
        "plan": prepared.plan,
    }


def publish_web_plan(
    conn, plan: Mapping[str, Any], *, requested_session_type: str,
    build_inputs: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Publish a web-built plan as the primary phone pairing's shared live plan.

    Never resurrects a consumed day: if the pairing already started a plan for
    ``for_date``, publishing is refused (returns None), matching the
    pre-generation ensure path. The shaping inputs that produced the plan are
    recorded on the row so the issuance is reproducible from the record.
    """
    pairing = ios_workflow.primary_phone_pairing(conn)
    if pairing is None:
        return None
    for_date = str(plan.get("for_date") or "")
    if not for_date:
        return None
    if ios_workflow.consumed_plan_for_date(conn, pairing, for_date):
        return None
    recorded_inputs = dict(build_inputs or {})
    session_type = str(plan.get("session_type") or requested_session_type)
    plan_json = json.dumps(dict(plan), separators=(",", ":"), default=str)
    load_catalogue = _reusable_load_catalogue(
        conn, for_date=for_date, session_type=session_type, plan=plan,
    )
    ready = ios_workflow.now()
    ready_iso = ios_workflow.iso(ready)
    plan_expires_at = ios_workflow.iso(
        plan_validity.plan_expires_at(ready, for_date)
    )
    requested = requested_session_type or "auto"
    return ios_workflow.issue_ready_plan(
        conn,
        device_id=pairing,
        pairing_device_id=pairing,
        requested_session_type=requested,
        session_type=session_type,
        settings={"session_type": requested, **recorded_inputs},
        build_inputs=recorded_inputs,
        for_date=for_date,
        plan_json=plan_json,
        readiness_json="{}",
        ready_at=ready_iso,
        request_expires_at=plan_expires_at,
        plan_expires_at=plan_expires_at,
        load_catalogue_json=load_catalogue,
        validity_fingerprint=plan_validity.fingerprint(conn, for_date),
    )


def current_shared_plan(conn) -> dict[str, Any]:
    """The primary pairing's live ready plan for the web UI, or a shared/null answer."""
    pairing = ios_workflow.primary_phone_pairing(conn)
    if pairing is None:
        return {"shared": False, "plan": None}
    row = ios_workflow.current_plan(conn, pairing)
    if row is None:
        return {"shared": True, "plan": None}
    now_iso = ios_workflow.now_iso()
    if (
        str(row["status"]) != "ready"
        or not row["plan_json"]
        or row["plan_expires_at"] is None
        or str(row["plan_expires_at"]) <= now_iso
        or not plan_validity.row_is_valid(conn, row)
    ):
        return {"shared": True, "plan": None}
    try:
        plan = json.loads(str(row["plan_json"]))
    except (TypeError, ValueError):
        return {"shared": True, "plan": None}
    if not isinstance(plan, dict):
        return {"shared": True, "plan": None}
    return {
        "shared": True,
        "plan": plan,
        "issued_plan_id": row["issued_plan_id"],
        "execution_id": row["execution_id"],
        "for_date": row["for_date"],
        "plan_expires_at": row["plan_expires_at"],
        "plan_origin": row["plan_origin"],
    }


def suggestion_facts(conn, issued_plan_id: str) -> dict[str, Any]:
    """Bounded server facts sent to the configured model for a plan suggestion."""
    row, plan, _now_iso = _load_plan_for_amendment(conn, issued_plan_id)
    for_date = str(row["for_date"])
    item_fields = (
        "order_index", "exercise_id", "sets", "reps_low", "reps_high", "reps_unit",
        "load_kg", "load_basis", "rir_target", "effort_model", "quality_stop",
        "rest_s", "essential", "substitution_for", "set_groups", "warmup",
        "unknown_load_reason",
    )
    items = [
        {key: item.get(key) for key in item_fields}
        for item in plan.get("items", [])
        if isinstance(item, Mapping)
    ]
    notes_raw = plan.get("notes")
    notes: dict[str, Any] = notes_raw if isinstance(notes_raw, dict) else {}
    constraints = []
    for rule in queries.athlete_constraints(conn, as_of=for_date):
        constraints.append({
            "kind": rule.get("kind"),
            "region": rule.get("region"),
            "severity": rule.get("severity"),
            "forbidden_patterns": json.loads(str(rule.get("forbidden_patterns") or "[]")),
            "forbidden_exercises": json.loads(str(rule.get("forbidden_exercises") or "[]")),
        })
    suitability = []
    for exercise_id, rating in queries.exercise_suitability(
        conn, as_of=for_date
    ).items():
        suitability.append({
            "exercise_id": exercise_id,
            "flags": suitability_values(rating),
        })
    allowed = [
        {
            "id": key,
            "display": str(value.get("display") or key),
            "pattern": value.get("pattern"),
        }
        for key, value in exercises.taxonomy().entities.items()
    ]
    return {
        "issued_plan_id": str(row["issued_plan_id"]),
        "for_date": for_date,
        "session_type": row["session_type"],
        "session_label": plan.get("session_label"),
        "items": items,
        "warnings": list(plan.get("warnings") or []),
        "session_time": notes.get("session_time"),
        "constraints": constraints,
        "suitability": suitability,
        "allowed_exercises": allowed,
    }


def amend_plan(conn, body: Mapping[str, Any]) -> dict[str, Any]:
    """Apply browser/AI amendments to a live ready plan and issue a replacement row."""
    issued_plan_id = body.get("issued_plan_id")
    if not isinstance(issued_plan_id, str) or not issued_plan_id.strip():
        raise PlanAmendmentError(400, "issued_plan_id is required", code="validation_failed")
    operations = body.get("items") if body.get("items") is not None else body.get("operations")
    if not isinstance(operations, list) or not operations:
        raise PlanAmendmentError(400, "items must be a non-empty list", code="validation_failed")
    prepared = _prepare_amendment(
        conn, issued_plan_id=issued_plan_id.strip(), operations=operations,
    )
    row = prepared.row
    plan = prepared.plan
    plan_json = json.dumps(plan, separators=(",", ":"), default=str)
    resolved_type = str(plan.get("session_type") or row["session_type"] or "")
    load_catalogue = row.get("load_catalogue_json") or _reusable_load_catalogue(
        conn, for_date=str(row["for_date"]), session_type=resolved_type, plan=plan,
    )
    ready = ios_workflow.now()
    ready_iso = ios_workflow.iso(ready)
    plan_expires_at = ios_workflow.iso(
        plan_validity.plan_expires_at(ready, str(row["for_date"]))
    )
    settings_raw = json.loads(str(row["settings_json"] or "{}"))
    inputs_raw = json.loads(str(row["build_inputs_json"] or "{}"))
    settings = settings_raw if isinstance(settings_raw, dict) else {}
    build_inputs = inputs_raw if isinstance(inputs_raw, dict) else {}
    try:
        issued = ios_workflow.issue_replacement_plan(
            conn,
            supersedes_issued_plan_id=str(row["issued_plan_id"]),
            device_id=str(row["pairing_device_id"]),
            pairing_device_id=str(row["pairing_device_id"]),
            requested_session_type=str(row["requested_session_type"] or "auto"),
            session_type=resolved_type,
            settings=settings,
            build_inputs=build_inputs,
            for_date=str(row["for_date"]),
            plan_json=plan_json,
            readiness_json=str(row["readiness_json"] or "{}"),
            ready_at=ready_iso,
            request_expires_at=plan_expires_at,
            plan_expires_at=plan_expires_at,
            load_catalogue_json=load_catalogue,
            validity_fingerprint=plan_validity.fingerprint(conn, str(row["for_date"])),
        )
    except ValueError as exc:
        raise PlanAmendmentError(409, str(exc), code="plan_changed") from exc
    return {
        "issued_plan_id": issued["issued_plan_id"],
        "execution_id": issued["execution_id"],
        "amended_from_issued_plan_id": row["issued_plan_id"],
        "plan_expires_at": plan_expires_at,
        "changes": prepared.changes,
    }

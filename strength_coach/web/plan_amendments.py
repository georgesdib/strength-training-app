"""Web-side amendment of a live iOS issued plan into a replacement issuance."""

from __future__ import annotations

import copy
import json
import logging
import math
from collections.abc import Mapping
from typing import Any

from strength_coach import plan_validity
from strength_coach.prescribe import catalogue, warmup
from strength_coach.prescribe import minimum_session as minimum_session_mod
from strength_coach.prescribe.models import PrescriptionItem, SetGroup, validate_plan_items
from strength_coach.store import ios_workflow

LOGGER = logging.getLogger(__name__)


class PlanAmendmentError(Exception):
    """A refused plan amendment with the browser-safe status, message and code."""

    def __init__(self, status: int, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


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
    updated = [
        {"percent": ramp.percent, "reps": ramp.reps, "load_kg": ramp.load_kg}
        for ramp in ramps
    ]
    item["warmup"] = updated


def _load_effect_changed(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Whether a plan item change invalidates a frozen VBT target."""
    keys = ("sets", "load_kg", "reps_low", "reps_high", "rir_target", "set_groups")
    return any(
        json.dumps(before.get(key), sort_keys=True, default=str)
        != json.dumps(after.get(key), sort_keys=True, default=str)
        for key in keys
    )


def _update_session_time(notes: dict[str, Any], items: list[dict[str, Any]]) -> None:
    """Refresh the planning minute estimate after a sets or warm-up change."""
    session_time = notes.get("session_time")
    if not isinstance(session_time, dict):
        return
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


def amend_plan(conn, body: Mapping[str, Any]) -> dict[str, Any]:
    """Apply browser edits to a live ready plan and issue a replacement plan row."""
    issued_plan_id = body.get("issued_plan_id")
    if not isinstance(issued_plan_id, str) or not issued_plan_id.strip():
        raise PlanAmendmentError(400, "issued_plan_id is required", code="validation_failed")
    edits = body.get("items")
    if not isinstance(edits, list) or not edits:
        raise PlanAmendmentError(400, "items must be a non-empty list", code="validation_failed")
    row = conn.execute(
        "SELECT * FROM ios_issued_plan WHERE issued_plan_id = ?",
        (issued_plan_id.strip(),),
    ).fetchone()
    if row is None:
        raise PlanAmendmentError(404, "issued plan not found", code="plan_not_found")
    row = dict(row)
    if row["superseded_at"] is not None:
        raise PlanAmendmentError(
            410, "a newer issued plan replaced this one", code="plan_superseded"
        )
    if row["consumed_at"] is not None:
        raise PlanAmendmentError(410, "issued plan has already been used", code="plan_consumed")
    if str(row["status"]) != "ready" or not row["plan_json"]:
        raise PlanAmendmentError(409, "the plan is not ready to amend", code="plan_not_ready")
    now = ios_workflow.now()
    now_iso = ios_workflow.iso(now)
    if row["plan_expires_at"] is not None and str(row["plan_expires_at"]) <= now_iso:
        raise PlanAmendmentError(410, "issued plan has expired", code="plan_expired")
    if not plan_validity.row_is_valid(conn, row):
        raise PlanAmendmentError(
            409, "settings changed since this plan was issued; request a new plan",
            code="plan_invalidated",
        )
    try:
        plan = json.loads(str(row["plan_json"]))
    except (TypeError, ValueError) as exc:
        raise PlanAmendmentError(
            400, "stored plan is not valid JSON", code="validation_failed"
        ) from exc
    if not isinstance(plan, dict) or not isinstance(plan.get("items"), list):
        raise PlanAmendmentError(400, "stored plan has no items", code="validation_failed")
    items = [item for item in plan["items"] if isinstance(item, dict)]
    if len(items) != len(plan["items"]):
        raise PlanAmendmentError(400, "stored plan has an invalid item", code="validation_failed")

    seen: set[int] = set()
    changed_indices: list[int] = []
    changed_exercises: list[str] = []
    cleared_vbt: list[str] = []
    for raw_edit in edits:
        if not isinstance(raw_edit, Mapping):
            raise PlanAmendmentError(400, "each item edit must be an object", code="validation_failed")
        index = _int_field(raw_edit.get("item_index"), "item_index", 0, len(items) - 1)
        if index in seen:
            raise PlanAmendmentError(400, "duplicate item_index", code="validation_failed")
        seen.add(index)
        before = items[index]
        if "exercise_id" in raw_edit and str(raw_edit["exercise_id"]) != str(before.get("exercise_id")):
            raise PlanAmendmentError(
                400, "item_index does not match exercise_id", code="validation_failed"
            )
        after = copy.deepcopy(before)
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
                new_groups.append({
                    "group_index": group_index,
                    "sets": sets,
                    "load_kg": _load_field(
                        raw_group.get("load_kg"), "load_kg", allow_none=False,
                    ),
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
        if json.dumps(after, sort_keys=True, default=str) != json.dumps(
                before, sort_keys=True, default=str):
            changed_indices.append(index)
            changed_exercises.append(str(after.get("exercise_id") or index))
            if _load_effect_changed(before, after):
                for key in ("vbt", "velocity_target", "vbt_basis"):
                    if after.get(key) is not None:
                        after[key] = None
                        cleared_vbt.append(str(after.get("exercise_id") or index))
            items[index] = after
    if not changed_indices:
        raise PlanAmendmentError(400, "no changes to amend", code="no_changes")
    try:
        validate_plan_items(items)
    except ValueError as exc:
        raise PlanAmendmentError(400, str(exc), code="validation_failed") from exc
    for index in changed_indices:
        _refresh_item_warmup(items[index])
    plan["items"] = items
    issues = plan.get("issues") if isinstance(plan.get("issues"), list) else []
    plan["executable"] = not issues and all(
        item.get("load_kg") is not None and item.get("unknown_load_reason") is None
        for item in items
    )
    notes_raw = plan.get("notes")
    notes: dict[str, Any] = notes_raw if isinstance(notes_raw, dict) else {}
    plan["notes"] = notes
    _update_session_time(notes, items)
    _update_top_set_note(plan, items)
    notes["amendment"] = {
        "amended_at": now_iso,
        "amended_from_issued_plan_id": row["issued_plan_id"],
        "changed_items": changed_exercises,
    }
    warnings = list(plan.get("warnings") or [])
    warnings.append(
        "Amended on the web from issued plan " + str(row["issued_plan_id"])[:8] + "."
    )
    if cleared_vbt:
        warnings.append(
            "Removed stale VBT targets for " + ", ".join(sorted(set(cleared_vbt))) + "."
        )
    plan["warnings"] = warnings
    plan_json = json.dumps(plan, separators=(",", ":"), default=str)
    resolved_type = str(plan.get("session_type") or row["session_type"] or "")
    try:
        load_catalogue = catalogue.dumps(
            catalogue.build_catalogue(
                conn, for_date=str(row["for_date"]), session_type=resolved_type,
            )
        )
    except Exception:  # boundary: the plan is still valid without a catalogue
        LOGGER.warning("amended plan load catalogue failed for %s", row["issued_plan_id"])
        load_catalogue = None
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
    }

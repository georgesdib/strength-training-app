"""Flagged Rust prescriber (issue #80, next step 2).

When `rust_resolver.enabled` is on, server-side generation runs:

    export input document -> Rust CLI subprocess -> independent validity
    check (`rust_validity`) -> conversion to the existing prescription
    format.

Owner decisions this module encodes:

* **Fail, never fall back.** A missing binary, a timeout, a non-zero
  exit, unparseable or invalid output, and a typed infeasibility all
  raise `ResolverBuildError` in the existing prescribe-failure style.
  The Python resolver is not consulted as a rescue.
* **No extra logging.** Nothing here logs; the caller keeps whatever
  logging the main resolver path already does. No shadow records.
* **Seed semantics.** A fresh prescribe draws entropy, unless the caller
  passes a stored seed (regeneration) or the UI seed override pins one.
  The seed used is stored in the generated-session snapshot
  (`generated_session.rust.seed`) so a regeneration can reuse it;
  amendments carry the snapshot (and therefore the seed) over unchanged
  and their substitution re-resolution stays Python in v1.
* **Conversion compatibility.** Items, ordered set groups (top set then
  back-offs; order is the only identity, DEC-RESOLVER-18), warm-up ramps
  (logged downstream at the RIR 6 warm-up sentinel, DEC-RIR-01), the
  generated-session snapshot, digests and the input hash all take the
  existing shapes, so the app, watch, offline catalogue, amend and
  discard paths consume a Rust prescription unchanged.

Null loads are handled as Python handles them: Rust solves e1RM-sourced
loads only, so a null Rust load keeps the Python item builder's outcome
for that slot (double-progression last working load, bodyweight 0,
power quality-stop, or an explicit unknown-load reason when Python also
has no basis). A Rust-solved load is never overwritten by the Python
builder, and an unknown e1RM basis is never invented: when Rust reports
`needs_load_basis`, the item keeps Python's explicit unknown (or its
last-working-load reuse, exactly as the Python path does).
"""

from __future__ import annotations

import hashlib
import json
import secrets
import subprocess
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from strength_coach.prescribe import generated as generated_snapshot
from strength_coach.prescribe import rust_export, rust_validity
from strength_coach.prescribe.canonical import canonical_json
from strength_coach.prescribe.models import PrescriptionItem, SetGroup, WarmupSet
from strength_coach.prescribe.resolver import ResolverBuildError
from strength_coach.prescribe.top_set import BACK_OFF, TOP_SET

#: Seeds stay inside the JSON-safe integer range every consumer (Python,
#: Swift, the web UI) round-trips exactly.
SEED_MAX = 2**53 - 1

FINGERPRINT_VERSION = "rust-resolver-input-v1"

# The item builder the engine supplies: (slot document, exercise id,
# order index) -> (item, warnings). It is the Python solver for one
# already-chosen exercise, used for item provenance and for the null
# loads Rust does not solve.
ItemBuilder = Callable[
    [Mapping[str, Any], str, int], tuple[PrescriptionItem, tuple[str, ...]]
]


def validate_seed(seed: int) -> int:
    if isinstance(seed, bool) or not isinstance(seed, int) or not 0 <= seed <= SEED_MAX:
        raise ResolverBuildError(
            "dispatch",
            f"rust resolver seed must be an integer from 0 to {SEED_MAX}",
        )
    return seed


def resolve_seed(explicit: int | None, override: int) -> tuple[int, str]:
    """The seed for one build and where it came from.

    An explicit caller seed (a regeneration reusing the stored snapshot
    seed) wins, then the UI override for debugging, then fresh entropy.
    """
    if explicit is not None:
        return validate_seed(explicit), "stored"
    if override is not None and int(override) >= 0:
        return validate_seed(int(override)), "override"
    return secrets.randbits(53), "entropy"


def seed_from_snapshot(snapshot: Mapping[str, Any] | None) -> int | None:
    """The stored Rust seed in a generated-session snapshot, if any."""
    if not isinstance(snapshot, Mapping):
        return None
    rust = snapshot.get("rust")
    if not isinstance(rust, Mapping):
        return None
    seed = rust.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int):
        return None
    return seed if 0 <= seed <= SEED_MAX else None


def run_rust_cli(cli_path: str, timeout_seconds: int, document: Mapping[str, Any]) -> dict:
    """Run the Rust CLI once: JSON document in, JSON document out.

    Every failure is a `ResolverBuildError`; there is no fallback. The
    CLI path is operator configuration (Settings -> Resolver -> Rust
    resolver), never request data, and is executed without a shell.
    """
    path = str(cli_path or "").strip()
    if not path:
        raise ResolverBuildError(
            "dispatch",
            "rust resolver is enabled but rust_resolver.cli_path is empty; "
            "set it in Settings -> Resolver -> Rust resolver or disable "
            "the Rust resolver",
        )
    payload = json.dumps(document, separators=(",", ":"), allow_nan=False)
    try:
        completed = subprocess.run(
            [path],
            input=payload,
            capture_output=True,
            text=True,
            timeout=max(1, int(timeout_seconds)),
            check=False,
        )
    except FileNotFoundError as exc:
        raise ResolverBuildError(
            "assignment_search",
            f"rust resolver CLI not found at {path!r}; build it with "
            "cargo build --release in rust/ or fix rust_resolver.cli_path "
            "in Settings -> Resolver -> Rust resolver",
            cause=exc,
            details={"rust_failure": "cli_missing", "cli_path": path},
        ) from exc
    except PermissionError as exc:
        raise ResolverBuildError(
            "assignment_search",
            f"rust resolver CLI at {path!r} is not executable",
            cause=exc,
            details={"rust_failure": "cli_not_executable", "cli_path": path},
        ) from exc
    except subprocess.TimeoutExpired as exc:
        raise ResolverBuildError(
            "assignment_search",
            f"rust resolver CLI timed out after {int(timeout_seconds)}s; "
            "raise rust_resolver.timeout_seconds or disable the Rust resolver",
            cause=exc,
            details={"rust_failure": "cli_timeout", "cli_path": path},
        ) from exc
    except OSError as exc:
        raise ResolverBuildError(
            "assignment_search",
            f"rust resolver CLI could not be run: {exc}",
            cause=exc,
            details={"rust_failure": "cli_os_error", "cli_path": path},
        ) from exc
    stdout = (completed.stdout or "").strip()
    if completed.returncode != 0:
        detail = _cli_error_detail(stdout) or (completed.stderr or "").strip()[:300]
        raise ResolverBuildError(
            "assignment_search",
            f"rust resolver CLI exited {completed.returncode}"
            + (f": {detail}" if detail else ""),
            details={
                "rust_failure": "cli_exit",
                "cli_path": path,
                "exit_code": completed.returncode,
            },
        )
    try:
        output = json.loads(stdout)
    except ValueError as exc:
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver CLI returned output that is not a JSON document",
            cause=exc,
            details={"rust_failure": "cli_invalid_json", "cli_path": path},
        ) from exc
    if not isinstance(output, dict):
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver CLI returned a non-object JSON document",
            details={"rust_failure": "cli_invalid_json", "cli_path": path},
        )
    return output


def _cli_error_detail(stdout: str) -> str | None:
    try:
        decoded = json.loads(stdout)
    except ValueError:
        return None
    if isinstance(decoded, dict) and isinstance(decoded.get("error"), dict):
        error = decoded["error"]
        return str(error.get("message") or error.get("code") or "") or None
    return None


def export_document(
    conn: Any,
    *,
    store: Any,
    for_date: str,
    session_type: str,
    seed: int,
    top_set_intent: str | None,
    deload_active: bool,
) -> dict[str, Any]:
    """The input document for one build, with per-request facts injected.

    The exporter resolves template/pools/history facts; two request facts
    it cannot see are stamped here: the top-set intent override and an
    active deload decision (as a top-set blocker only — schema v4/v5 has
    no core deload modifier, so nothing can double-apply; the deload
    load/set reduction itself is applied by the existing Python
    reducer after conversion, so its scope rules are preserved
    exactly). Competition taper/peak are exporter-resolved.
    """
    from strength_coach.prescribe.time_fit import SessionTargetRequired

    try:
        document = rust_export.build_document(
            conn,
            for_date=for_date,
            session_type=session_type,
            seed=seed,
            store=store,
        )
    except SessionTargetRequired:
        # The existing prescribe-failure for a missing session target
        # keeps its own code/message; it is not a Rust failure.
        raise
    except Exception as exc:
        raise ResolverBuildError(
            "pool_generation",
            f"rust resolver input export failed: {exc}",
            cause=exc,
            details={"rust_failure": "export_failed"},
        ) from exc
    if top_set_intent is not None:
        document["constraints"]["top_set"]["intent"] = str(top_set_intent)
    if deload_active:
        document["constraints"]["top_set"]["blockers"]["deload"] = True
    return document


@dataclass(frozen=True)
class ConvertedSession:
    """A validated Rust result converted to prescription items + notes."""

    items: tuple[PrescriptionItem, ...]
    warnings: tuple[str, ...]
    assignment: tuple[tuple[str, str], ...]
    omitted_slots: tuple[dict[str, Any], ...]
    top_set_note: dict[str, Any]
    pending_ratings: tuple[str, ...]
    candidate_pools: dict[str, list[str]]
    choose_one: dict[str, str | None]
    volume_ledger: list[dict[str, Any]]
    time_estimate_minutes: float
    diagnostics: dict[str, Any]
    rust_warnings: tuple[dict[str, Any], ...]


def _top_set_note(entry: Mapping[str, Any] | None) -> dict[str, Any]:
    """The frozen top-set outcome in the existing plan shape (DEC-RESOLVER-24)."""
    if not entry:
        return {
            "status": "not_applicable",
            "reason_code": "blocked_by_design",
            "reason": "session has no eligible main lift",
        }
    status = str(entry.get("status") or "not_applicable")
    reason = entry.get("reason")
    if status == "applied":
        top = entry.get("top_set") or {}
        back_offs = entry.get("back_offs") or []
        return {
            "status": "applied",
            "reason_code": "applied",
            "reason": "rust resolver top set + back-off set(s)",
            "top_set_rir": top.get("rir"),
            "top_set_load_kg": top.get("load_kg"),
            "backoff_load_kg": back_offs[-1].get("load_kg") if back_offs else None,
        }
    # Rust blocker codes map onto the Python reason-code contract:
    # design blocks are not_applicable/fallback by intent in Rust already;
    # the code names the class, the prose names the blocker.
    design_blockers = {"deload", "taper", "flare"}
    if reason in design_blockers:
        reason_code = "blocked_by_design"
        text = f"{str(reason).replace('_', ' ')}: straight sets"
    elif reason == "intent_off":
        reason_code, text = "intent_off", "top-set intent is off"
    elif reason == "fewer_than_two_sets":
        reason_code, text = "fewer_than_two_sets", "one working set cannot form top plus back-off"
    elif reason == "outside_policy":
        reason_code, text = "outside_policy", "lift is not top-set eligible in the resolver policy"
    elif reason == "no_usable_load":
        reason_code, text = "no_usable_load", "no usable main-lift load"
    elif reason == "safety_override":
        reason_code, text = "blocked_by_design", "safety override: straight sets"
    else:
        reason_code = "blocked_by_design"
        text = str(reason or "top set not applied")
    return {"status": status, "reason_code": reason_code, "reason": text}


def convert(
    document: Mapping[str, Any],
    output: Mapping[str, Any],
    *,
    item_builder: ItemBuilder,
    require_can_do: bool,
) -> ConvertedSession:
    """Validate the Rust output, then convert it to prescription items.

    Raises `ResolverBuildError` on infeasibility or any validity
    violation: the validity gate is independent of the Rust core, and a
    tampered or buggy output must fail the prescribe, not be repaired.
    """
    try:
        violations = rust_validity.validate_output(dict(document), dict(output))
    except Exception as exc:  # the gate must fail the build, never escape raw
        raise ResolverBuildError(
            "final_integrity",
            f"rust resolver output failed validity check: malformed output ({exc})",
            details={"rust_failure": "validity"},
        ) from exc
    if violations:
        summary = "; ".join(
            f"{violation.code}: {violation.message}" for violation in violations[:5]
        )
        raise ResolverBuildError(
            "final_integrity",
            f"rust resolver output failed validity check: {summary}",
            details={
                "rust_failure": "validity",
                "violations": [violation.as_dict() for violation in violations],
            },
        )
    if output.get("status") == "infeasible":
        infeasibility = output.get("infeasibility") or {}
        constraint = str(infeasibility.get("constraint") or "infeasible")
        slot_id = infeasibility.get("slot_id")
        detail = str(infeasibility.get("detail") or "")
        raise ResolverBuildError(
            "assignment_search",
            "rust resolver found no feasible session "
            f"({constraint}" + (f" for slot {slot_id}" if slot_id else "") + ")"
            + (f": {detail}" if detail else "")
            + "; disable the Rust resolver in Settings -> Resolver to use "
            "the Python resolver",
            details={
                "rust_failure": "infeasible",
                "constraint": constraint,
                "slot_id": slot_id,
            },
        )
    if output.get("status") != "resolved":
        raise ResolverBuildError(
            "final_integrity",
            f"rust resolver returned unknown status {output.get('status')!r}",
            details={"rust_failure": "unknown_status"},
        )

    slots = {str(slot["id"]): slot for slot in document.get("slots") or []}
    warnings: list[str] = []
    items: list[PrescriptionItem] = []
    assignment: list[tuple[str, str]] = []
    top_set_note: dict[str, Any] | None = None
    pending: list[str] = []
    for order_index, entry in enumerate(output.get("assignment") or []):
        slot_id = str(entry["slot_id"])
        exercise_id = str(entry["exercise_id"])
        slot = slots[slot_id]
        assignment.append((slot_id, exercise_id))
        candidate = next(
            c for c in slot.get("candidates") or [] if c.get("exercise_id") == exercise_id
        )
        if require_can_do and candidate.get("suitability") is None:
            pending.append(exercise_id)
        item, item_warnings = item_builder(slot, exercise_id, order_index)
        warnings.extend(item_warnings)
        item = _apply_rust_entry(item, slot, candidate, entry)
        items.append(item)
        if slot.get("role") == "main":
            top_set_note = _top_set_note(entry.get("top_set"))

    rust_warnings = tuple(
        dict(warning) for warning in output.get("warnings") or []
        if isinstance(warning, Mapping)
    )
    omitted: list[dict[str, Any]] = []
    for warning in rust_warnings:
        code = str(warning.get("code") or "")
        message = str(warning.get("message") or code)
        slot_id = warning.get("slot_id")
        if code in {
            "slot_skipped_no_eligible_candidate",
            "choose_one_group_skipped_no_eligible_candidate",
            "required_patterns_relaxed_omitted_slots",
        }:
            # Omitted-slot warnings are carried, never dropped: the
            # athlete sees which slot the session lost and why.
            warnings.append(message)
            if slot_id:
                exclusions = [
                    row
                    for row in (output.get("diagnostics") or {}).get("exclusions") or []
                    if isinstance(row, Mapping) and row.get("slot_id") == slot_id
                ]
                cause = (
                    "injury"
                    if any(row.get("reason") == "injury_excluded" for row in exclusions)
                    else "mixed"
                )
                omitted.append(
                    {
                        "slot": str(slot_id),
                        "cause": cause,
                        "reason": message,
                        "excluded": {},
                    }
                )
        elif code == "needs_load_basis" or code in {"search_budget_bound", "dwell_all_at_cap", "unrated_selected"}:
            warnings.append(message)
        elif code == "unknown_load_basis":
            # The Python item builder already warned for the null load it
            # handled; a second copy would only duplicate it.
            continue
        else:
            warnings.append(message)

    candidate_pools = {
        str(slot["id"]): [
            str(candidate["exercise_id"]) for candidate in slot.get("candidates") or []
        ]
        for slot in document.get("slots") or []
    }
    assigned = dict(assignment)
    choose_one = {
        str(group["id"]): next(
            (slot_id for slot_id in group.get("slot_ids") or [] if slot_id in assigned),
            None,
        )
        for group in document.get("choose_one_groups") or []
    }
    return ConvertedSession(
        items=tuple(items),
        warnings=tuple(dict.fromkeys(warnings)),
        assignment=tuple(assignment),
        omitted_slots=tuple(omitted),
        top_set_note=top_set_note or _top_set_note(None),
        pending_ratings=tuple(sorted(set(pending))),
        candidate_pools=candidate_pools,
        choose_one=choose_one,
        volume_ledger=[dict(row) for row in output.get("volume_ledger") or []],
        time_estimate_minutes=float(output.get("time_estimate_minutes") or 0.0),
        diagnostics=dict(output.get("diagnostics") or {}),
        rust_warnings=rust_warnings,
    )


def _apply_rust_entry(
    item: PrescriptionItem,
    slot: Mapping[str, Any],
    candidate: Mapping[str, Any],
    entry: Mapping[str, Any],
) -> PrescriptionItem:
    """Overlay the Rust-solved facts on the Python-built item.

    Rust owns selection, the e1RM-solved load, the effective RIR, the
    top-set/back-off groups and the warm-up ramp. Python owns the item
    provenance (load basis, increment, reps unit, effort model, e1RM
    reference) and every load Rust left null.
    """
    scheme = slot.get("scheme") or {}
    rust_load = entry.get("load_kg")
    groups: tuple[SetGroup, ...] = ()
    top_block = entry.get("top_set") or {}
    if top_block.get("status") == "applied" and top_block.get("top_set"):
        top = top_block["top_set"]
        groups = (
            SetGroup(
                role=TOP_SET,
                sets=int(top["sets"]),
                load_kg=float(top["load_kg"]),
                reps_low=int(top["reps_low"]),
                reps_high=int(top["reps_high"]),
                rir_target=int(top["rir"]) if top.get("rir") is not None else None,
            ),
            *(
                SetGroup(
                    role=BACK_OFF,
                    sets=int(group["sets"]),
                    load_kg=float(group["load_kg"]),
                    reps_low=int(group["reps_low"]),
                    reps_high=int(group["reps_high"]),
                    rir_target=(
                        int(group["rir"]) if group.get("rir") is not None else None
                    ),
                )
                for group in top_block.get("back_offs") or []
            ),
        )
    heaviest = max(
        [float(group.load_kg) for group in groups if group.load_kg is not None]
        or ([float(rust_load)] if rust_load is not None else [0.0])
    )
    warmups = tuple(
        WarmupSet(
            percent=round(float(warmup["load_kg"]) / heaviest, 3) if heaviest > 0 else 0.0,
            reps=int(warmup["reps"]),
            load_kg=float(warmup["load_kg"]),
        )
        for warmup in entry.get("warmups") or []
    )
    adjusted_e1rm = entry.get("adjusted_e1rm_kg")
    basis = candidate.get("e1rm_basis") or {}
    basis_kg = basis.get("kg")
    load_factor = item.load_factor
    if adjusted_e1rm is not None and basis_kg:
        load_factor = float(adjusted_e1rm) / float(basis_kg)

    updates: dict[str, Any] = {
        "sets": int(entry["sets"]),
        "reps_low": int(entry["reps_low"]),
        "reps_high": int(entry["reps_high"]),
        "essential": bool(slot.get("essential")),
        "rest_s": scheme.get("rest_seconds"),
        "set_groups": groups,
        # The ramp Rust computed from the heaviest group; downstream it
        # is logged at the RIR 6 warm-up sentinel like any Python ramp.
        # An empty Rust ramp on a null-load item keeps the Python ramp
        # for the load Python supplied (double progression / bodyweight).
        "warmup": warmups if warmups else item.warmup,
        "load_factor": load_factor,
    }
    if adjusted_e1rm is not None:
        updates["e1rm_kg"] = float(adjusted_e1rm)
    if rust_load is not None:
        # Summary load/RIR follow the back-off group when structured,
        # exactly as the Python top-set stage leaves them.
        if groups:
            updates["load_kg"] = groups[-1].load_kg
            updates["rir_target"] = groups[-1].rir_target
        else:
            updates["load_kg"] = float(rust_load)
            updates["rir_target"] = (
                int(entry["effective_rir"])
                if entry.get("effective_rir") is not None
                else item.rir_target
            )
        updates["unknown_load_reason"] = None
        updates["load_basis"] = "external"
    elif entry.get("needs_load_basis"):
        # Unknown e1RM basis: Python's handling stands (last working
        # load reuse with its warning, or its explicit unknown reason).
        # The effective RIR Rust computed still describes the effort.
        if entry.get("effective_rir") is not None and item.effort_model == "rir":
            updates["rir_target"] = int(entry["effective_rir"])
    # Remaining nulls (power, bodyweight, double progression,
    # not-loadable) keep the Python item exactly as built.
    item = replace(item, **updates)
    intensity = None
    if item.load_kg not in (None, 0) and item.e1rm_kg not in (None, 0):
        weighted = (
            sum(float(group.load_kg or 0) * group.sets for group in groups)
            / sum(group.sets for group in groups)
            if groups
            else float(item.load_kg)
        )
        intensity = weighted / float(item.e1rm_kg)
    return replace(item, intensity=intensity)


def input_hash(document: Mapping[str, Any], assignment: tuple[tuple[str, str], ...]) -> str:
    """Audit fingerprint of the exact Rust input document + assignment.

    The document carries history-derived facts; only its hash is stored.
    The seed travels inside the document, so the hash moves with it.
    """
    payload = {
        "fingerprint_version": FINGERPRINT_VERSION,
        "document": document,
        "assignment": [list(pair) for pair in assignment],
    }
    body = canonical_json(payload, path="rust_resolver_input")
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def snapshot_and_metadata(
    *,
    document: Mapping[str, Any],
    converted: ConvertedSession,
    for_date: str,
    session_type: str,
    seed: int,
    seed_source: str,
    template_digest: str,
    policy_digest: str,
    catalogue_digest: str,
    cli_path: str,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The generated-session snapshot + resolver metadata, existing shapes.

    Same keys the Python resolver stamps (assignment, slot specs,
    digests, candidate pools, choose-one, pending ratings, top set), so
    persistence, amend, dwell history and the offline catalogue read a
    Rust prescription exactly like a Python one. The Rust provenance
    (seed, search diagnostics, volume ledger) is additive under `rust`;
    `beam`/`evaluator` carry the Rust search/quality diagnostics in the
    slots readers already dump as JSON.
    """
    digest = input_hash(document, converted.assignment)
    slots_by_id = {str(slot["id"]): slot for slot in document.get("slots") or []}
    snapshot_slots = []
    for slot_id, exercise_id in converted.assignment:
        slot = slots_by_id[slot_id]
        scheme = slot.get("scheme") or {}
        snapshot_slots.append(
            {
                "id": slot_id,
                "exercise_id": exercise_id,
                "sets": int(scheme["sets"]),
                "reps_low": int(scheme["reps_low"]),
                "reps_high": int(scheme["reps_high"]),
                "rir_low": scheme.get("rir_low"),
                "rir_high": scheme.get("rir_high"),
                "rest_s": scheme.get("rest_seconds"),
                "essential": bool(slot.get("essential")),
                "load_source": str(scheme.get("load_source")),
                "power": bool(scheme.get("power")),
                "quality_stop": scheme.get("quality_stop"),
            }
        )
    rust_block = {
        "seed": seed,
        "seed_source": seed_source,
        "schema_version": document.get("schema_version"),
        "cli_path": Path(str(cli_path)).name,
        "search": (converted.diagnostics.get("search") or {}),
        "volume_ledger": converted.volume_ledger,
        "time_estimate_minutes": converted.time_estimate_minutes,
        "warnings": [dict(warning) for warning in converted.rust_warnings],
    }
    generated_session = {
        "choose_one": converted.choose_one,
        "for_date": for_date,
        "session_type": session_type,
        "assignment": dict(converted.assignment),
        "assignment_order": [list(pair) for pair in converted.assignment],
        "slots": snapshot_slots,
        "template_digest": template_digest,
        "policy_digest": policy_digest,
        "catalogue_digest": catalogue_digest,
        "input_hash": digest,
        "fingerprint_version": FINGERPRINT_VERSION,
        "fingerprint_scope": "rust resolver input document and assignment",
        "candidate_pools": converted.candidate_pools,
        "beam": converted.diagnostics.get("search") or {},
        "evaluator": {
            "quality_key": converted.diagnostics.get("quality_key"),
            "limitations": converted.diagnostics.get("limitations") or [],
        },
        "top_set": converted.top_set_note,
        "rust": rust_block,
    }
    try:
        generated_snapshot.validate_snapshot(generated_session)
    except generated_snapshot.SnapshotError as exc:
        raise ResolverBuildError(
            "final_integrity",
            f"rust generated-session snapshot is invalid: {exc}",
            cause=exc,
            details={"rust_failure": "snapshot_invalid"},
        ) from exc
    metadata = {
        "assignment": dict(converted.assignment),
        "assignment_order": [list(pair) for pair in converted.assignment],
        "slots": snapshot_slots,
        "template_digest": template_digest,
        "policy_digest": policy_digest,
        "catalogue_digest": catalogue_digest,
        "input_hash": digest,
        "fingerprint_version": FINGERPRINT_VERSION,
        "fingerprint_scope": "rust resolver input document and assignment",
        "candidate_pools": converted.candidate_pools,
        "beam": converted.diagnostics.get("search") or {},
        "evaluator": generated_session["evaluator"],
        "top_set": converted.top_set_note,
        "pending_ratings": list(converted.pending_ratings),
        "choose_one": converted.choose_one,
        "pool_warnings": [],
        "rust": rust_block,
        "generated_session": generated_session,
    }
    return generated_session, metadata


def preview_parts(prescription: Any) -> dict[str, Any]:
    """Resolver-preview fields for a Rust-built prescription.

    The web/CLI preview panels render assignment/choices/beam/digests;
    with the Rust flag on the preview must show the Rust build, not a
    Python one, so the same fields are synthesised from the converted
    snapshot metadata (beam carries the Rust search diagnostics).
    """
    metadata = dict(prescription.notes.get("resolver") or {})
    generated = dict(metadata.get("generated_session") or {})
    assignment = dict(generated.get("assignment") or {})
    pools = dict(metadata.get("candidate_pools") or {})
    choices = []
    order = generated.get("assignment_order") or list(assignment)
    for entry in order:
        slot_id = entry[0] if isinstance(entry, (list, tuple)) else entry
        chosen = assignment.get(slot_id)
        if chosen is None:
            continue
        ranked = list(pools.get(slot_id) or [])
        choices.append(
            {
                "slot_id": slot_id,
                "chosen": chosen,
                "pattern": None,
                "rank": ranked.index(chosen) + 1 if chosen in ranked else None,
                "pool_size": len(ranked),
                "alternatives": [item for item in ranked if item != chosen],
                "suggestions": [],
                "reasons": ["selected by the Rust resolver (flagged prescriber)"],
            }
        )
    return {
        "assignment": assignment,
        "choices": choices,
        "beam": metadata.get("beam"),
        "policy_digest": metadata.get("policy_digest"),
        "catalogue_digest": metadata.get("catalogue_digest"),
        "template_digest": metadata.get("template_digest"),
        "input_hash": metadata.get("input_hash"),
    }

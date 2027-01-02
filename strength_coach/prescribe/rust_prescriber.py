"""Flagged Rust prescriber (issue #80, next step 2).

When `rust_resolver.enabled` is on, server-side generation runs:

    export input document -> Rust CLI subprocess -> conversion to the
    existing prescription format.

Owner decisions this module encodes:

* **Fail, never fall back.** A missing binary, a timeout, a non-zero
  exit, unparseable or invalid output, and a typed infeasibility all
  raise `ResolverBuildError` in the existing prescribe-failure style.
  The Python resolver is not consulted as a rescue.
* **No extra logging.** Nothing here logs; the caller keeps whatever
  logging the main resolver path already does. No shadow records.
* **Seed semantics.** Shared with the Python resolver (issue #113
  stage 3; `prescribe/seed.py`). Precedence: the UI seed override pins a
  seed for debugging and wins over everything; otherwise a
  regeneration/rebuild of the same date and session type reuses the
  seed stored in the latest stored plan's snapshot
  (`generated_session.seed`, with the legacy `generated_session.rust.seed`
  still read, on the prescription row or the issued-plan row, looked up
  by the `build_prescription`
  adapter every production entry point funnels through — web prescribe,
  CLI `--force`, the iOS plan worker and pre-generation); otherwise a
  fresh prescribe draws entropy. Amendments carry the snapshot (and
  therefore the seed) over unchanged; a forced substitution/addition
  re-resolution (issue #88 part B, `resolve_forced_exercise`) resolves
  its seed the same way — override, then the stored plan seed for the
  date/type, then entropy — so amending a Rust plan stays on its draw.
* **Conversion compatibility.** Items, ordered set groups (top set then
  back-offs; order is the only identity, DEC-RESOLVER-18), warm-up ramps
  (typed `"warm_up"` in the document, schema v11; the stored RIR 6
  sentinel, DEC-RIR-01/05, is stamped downstream at the
  storage/logging boundary only), the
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

Forced substitution/addition (issue #88 part B) is the one place the
item builder is *not* the Python solver: the athlete already chose the
exercise, so `resolve_forced_exercise` exports a document with one
appended forced slot, prunes/neutralises the session constraints so
the single slot resolves on its own, runs the core first (issue #98
PR 2: no adapter pre-validation duplicate), and converts through the
same conversion with a base item built directly from
candidate/taxonomy facts. The core's typed exclusion — or its
invalid-load-fact refusal, or an unknown spinal cost on an otherwise
eligible pick — maps to `ResolverBuildError` (`forced_ineligible` /
`forced_invalid_load_fact`, naming the reason/shape and remedy; fail,
never fall back, no hybrid Python solve). Broader shapes (bodyweight,
power/quality-stop, double-progression, time-based, not-loadable,
latest-load, no-e1RM-basis) resolve through the typed load fact.
"""

from __future__ import annotations

import hashlib
import json
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from strength_coach import settings_profile
from strength_coach.features import deload as deload_feature
from strength_coach.features import vbt_calibration
from strength_coach.prescribe import deload as prescribe_deload
from strength_coach.prescribe import gather, rust_export, session_choice, templates
from strength_coach.prescribe import generated as generated_snapshot
from strength_coach.prescribe import minimum_session as minimum_session_mod
from strength_coach.prescribe import seed as seed_mod
from strength_coach.prescribe.models import PrescriptionItem, SetGroup, WarmupSet
from strength_coach.prescribe.resolver import ResolverBuildError
from strength_coach.prescribe.resolver_settings import ResolverSettings
from strength_coach.prescribe.top_set import BACK_OFF, TOP_SET
from strength_coach.utils import exercises

#: Re-exported from the shared seed module (issue #113 stage 3).
SEED_MAX = seed_mod.SEED_MAX

#: Names the input-hash recipe, so a recipe change cannot silently
#: reuse an old fingerprint. Mechanism, not policy.
FINGERPRINT_VERSION = "rust-resolver-input-v2"

# The item builder the engine supplies: (slot document, exercise id,
# order index) -> (item, warnings). It is the Python solver for one
# already-chosen exercise, used for item provenance and for the null
# loads Rust does not solve.
ItemBuilder = Callable[
    [Mapping[str, Any], str, int], tuple[PrescriptionItem, tuple[str, ...]]
]


def validate_seed(seed: int) -> int:
    try:
        return seed_mod.validate_seed(seed)
    except seed_mod.SeedError as exc:
        raise ResolverBuildError("dispatch", str(exc)) from exc


def resolve_seed(explicit: int | None, override: int) -> tuple[int, str]:
    """The seed for one build and where it came from (shared seed model)."""
    try:
        return seed_mod.resolve_seed(explicit, override)
    except seed_mod.SeedError as exc:
        raise ResolverBuildError("dispatch", str(exc)) from exc


def seed_from_snapshot(snapshot: Mapping[str, Any] | None) -> int | None:
    """The stored session seed in a generated-session snapshot, if any.

    The top-level ``seed`` (both paths, issue #113 stage 3) wins; the legacy
    ``rust.seed`` of older Rust snapshots is still read so a regeneration
    after upgrade stays on its draw.
    """
    if not isinstance(snapshot, Mapping):
        return None
    seed = snapshot.get("seed")
    if isinstance(seed, bool) or not isinstance(seed, int):
        rust = snapshot.get("rust")
        seed = rust.get("seed") if isinstance(rust, Mapping) else None
    if isinstance(seed, bool) or not isinstance(seed, int):
        return None
    return seed if 0 <= seed <= SEED_MAX else None


def stored_seed_for(conn, *, for_date: str, session_type: str) -> int | None:
    """The seed of the latest stored plan for one date/type, if any.

    Regeneration entry points all rebuild through ``build_prescription``;
    reusing the stored seed there keeps a rebuild of the same date/type
    on the same random draw instead of re-rolling selection. The stored
    plan lives in one of two places depending on the flow: the
    prescription row (CLI ``run``/``--force``) or the issued-plan row
    (web publish for today, iOS plan worker, pre-generation). A build
    with nothing stored yet (first prescribe, exploratory web build)
    has no stored seed and draws entropy. Missing/malformed rows are
    simply no stored seed, never a build failure.
    """
    candidates: list[tuple[str, int | None]] = []
    try:
        row = conn.execute(
            "SELECT created_at, generated_session_json FROM prescription "
            "WHERE for_date = ? AND session_type = ? "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (str(for_date), str(session_type)),
        ).fetchone()
    except Exception:
        row = None
    if row is not None:
        try:
            snapshot = generated_snapshot.load_snapshot(row[1])
        except generated_snapshot.SnapshotError:
            snapshot = None
        candidates.append((str(row[0] or ""), seed_from_snapshot(snapshot)))
    try:
        row = conn.execute(
            "SELECT created_at, plan_json FROM ios_issued_plan "
            "WHERE for_date = ? AND session_type = ? AND plan_json IS NOT NULL "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (str(for_date), str(session_type)),
        ).fetchone()
    except Exception:
        row = None
    if row is not None:
        try:
            plan = json.loads(str(row[1]))
        except (TypeError, ValueError):
            plan = None
        snapshot = plan.get("generated_session") if isinstance(plan, Mapping) else None
        candidates.append((str(row[0] or ""), seed_from_snapshot(snapshot)))
    seeded = [(created, seed) for created, seed in candidates if seed is not None]
    if not seeded:
        return None
    return max(seeded)[1]


def _run_rust_process(
    cli_path: str,
    timeout_seconds: int,
    document: Mapping[str, Any],
    *extra_args: str,
) -> dict:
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
            [path, *extra_args],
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
                "error_detail": detail,
                "config_errors": _cli_config_errors(stdout),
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


def run_rust_cli(cli_path: str, timeout_seconds: int, document: Mapping[str, Any]) -> dict:
    """Run the resolver CLI in its normal resolve mode."""
    return _run_rust_process(cli_path, timeout_seconds, document)


def run_rust_vbt_cli(
    cli_path: str, timeout_seconds: int, document: Mapping[str, Any]
) -> dict:
    """Run the resolver CLI in calibration-only mode over the narrow VBT input."""
    return _run_rust_process(cli_path, timeout_seconds, document, "--vbt-only")


def run_rust_deload_cli(
    cli_path: str, timeout_seconds: int, document: Mapping[str, Any]
) -> dict:
    """Run the resolver CLI in deload-only mode over the narrow deload input."""
    return _run_rust_process(cli_path, timeout_seconds, document, "--deload-only")


def run_rust_context_cli(
    cli_path: str, timeout_seconds: int, document: Mapping[str, Any]
) -> dict:
    """Run the narrow programme/injury context derivation without selection."""
    return _run_rust_process(cli_path, timeout_seconds, document, "--context-only")


def run_rust_volume_cli(
    cli_path: str, timeout_seconds: int, document: Mapping[str, Any]
) -> dict:
    """Run the narrow read-only volume/under-MEV/exposure derivation."""
    return _run_rust_process(cli_path, timeout_seconds, document, "--volume-only")


def run_rust_spinal_cli(
    cli_path: str, timeout_seconds: int, document: Mapping[str, Any]
) -> dict:
    """Run the core weekly spinal-cost derivation only."""
    return _run_rust_process(cli_path, timeout_seconds, document, "--spinal-only")


def run_rust_continuity_cli(
    cli_path: str, timeout_seconds: int, document: Mapping[str, Any]
) -> dict:
    """Run the core continuity calibration only."""
    return _run_rust_process(cli_path, timeout_seconds, document, "--continuity-only")


def schedule_session(conn, *, for_date: str) -> session_choice.SessionChoice:
    """The core's choice of session for ``for_date`` (``--schedule-only``)."""
    settings = ResolverSettings.load(conn, for_date)
    output = _run_rust_process(
        settings.rust_cli_path,
        settings.rust_timeout_seconds,
        rust_export.build_schedule_document(conn, for_date=for_date),
        "--schedule-only",
    )
    session_type = output.get("session_type")
    accessory = session_type == minimum_session_mod.ACCESSORY_SESSION_TYPE
    target = output.get("target_minutes")
    reasons = output.get("reasons")
    if (
        not (accessory or session_type in templates.SESSION_TYPES)
        or accessory is (target is None)
        or not isinstance(reasons, Mapping)
    ):
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver CLI returned a malformed session choice",
        )
    return session_choice.SessionChoice(
        str(session_type),
        target_minutes=None if target is None else int(target),
        reasons={str(name): str(reason) for name, reason in reasons.items()},
    )


def _cli_error_detail(stdout: str) -> str | None:
    try:
        decoded = json.loads(stdout)
    except ValueError:
        return None
    if isinstance(decoded, dict) and isinstance(decoded.get("error"), dict):
        error = decoded["error"]
        return str(error.get("message") or error.get("code") or "") or None
    return None


def _cli_config_errors(stdout: str) -> list[dict[str, str]]:
    """Every configuration problem the core named, by document and key (issue #172)."""
    try:
        return list(json.loads(stdout)["error"]["errors"])
    except (ValueError, KeyError, TypeError):
        return []


def export_document(
    conn: Any,
    *,
    store: Any,
    for_date: str,
    session_type: str,
    seed: int,
    top_set_intent: str | None,
    deload_context: deload_feature.DeloadContext | None = None,
    forced_slot: rust_export.ForcedSlot | None = None,
    technique_throttle: bool = False,
    technique_throttle_pattern: Any | None = None,
    minimum_session: bool = False,
    minimum_target_minutes: int | None = None,
    minimum_include_main: bool = False,
    illness_recovery: bool = False,
    required_minutes: int | None = None,
    history_frame: Any | None = None,
    request_catalogue: bool = False,
) -> dict[str, Any]:
    """The input document for one build, with per-request facts injected.

    The exporter resolves template/pools/history facts plus the raw
    deload schedule/ledger rows and resolved trigger policy for the
    caller's `DeloadContext` (schema v23, issue #125: the core
    derives the decision; no applied/suggestion fact is stamped);
    the request facts it cannot see are stamped here: the top-set
    intent override and the technique/minimum request state
    (schema v9, issue #96 PR C: the request is supplied as a fact
    and the core owns the arithmetic, so no Python reducer runs
    flag-on and nothing can double-apply). Competition taper/peak
    are exporter-resolved. `history_frame` is the build's already-loaded
    clean-set frame; passing it avoids the exporter's repeated history queries.
    """
    from strength_coach.prescribe.time_fit import SessionTargetRequired

    try:
        document = rust_export.build_document(
            conn,
            for_date=for_date,
            session_type=session_type,
            seed=seed,
            store=store,
            history_frame=history_frame,
            forced_slot=forced_slot,
            deload_context=deload_context,
            accessory_target_minutes=minimum_target_minutes,
            request_catalogue=request_catalogue,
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
    session_fit = document["session_fit"]
    if technique_throttle:
        from strength_coach.prescribe import technique_throttle as technique_mod

        include_main, scope = technique_mod._scope_patterns(
            technique_throttle_pattern
        )
        session_fit["technique"].update(
            {
                "requested": True,
                "include_main": bool(include_main),
                "patterns": sorted(scope) if scope is not None else None,
                "pattern_note": technique_mod._note_pattern(
                    technique_throttle_pattern, include_main, scope
                ),
            }
        )
    if minimum_session and not session_fit["minimum"].get("accessories_only"):
        session_fit["minimum"].update(
            {
                "requested": True,
                # Explicit target or the YAML default the exporter
                # supplied; the core validates membership. An
                # explicit accessory-only shape already carries
                # its typed requested target from the exporter
                # (schema v24) and is never restamped here.
                "target_minutes": int(
                    minimum_target_minutes
                    or session_fit["config"]["default_target_minutes"]
                ),
                "include_main": bool(minimum_include_main),
                "accessories_only": False,
            }
        )
    if illness_recovery:
        # Stated as a fact; the core sets the recovery shape (MOD-ILL-001).
        session_fit["illness_recovery"] = {
            "target_minutes": (
                None if minimum_target_minutes is None else int(minimum_target_minutes)
            ),
        }
    if required_minutes is not None:
        # One target, stated twice (selection constraint and
        # time-fit fact) so the two can never disagree.
        session_fit["time_fit"]["target_minutes"] = int(required_minutes)
        document["constraints"]["time_target_minutes"] = int(required_minutes)
    return document


def catalogue_from_output(
    output: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The exact load catalogue from a resolved Rust output.

    Best effort (issue #137): a typed core error passes through;
    a malformed catalogue object is omitted with a typed adapter
    error rather than stored or failing the plan. Returns
    `(catalogue, error)` with at most one non-None.
    """
    error = output.get("load_catalogue_error")
    if isinstance(error, Mapping) and error.get("code"):
        return None, {"code": str(error["code"]), "message": str(error.get("message") or "")}
    catalogue = output.get("load_catalogue")
    if catalogue is None:
        return None, {
            "code": "catalogue_missing",
            "message": "rust resolver returned no load catalogue for an issuance request",
        }
    if (
        not isinstance(catalogue, Mapping)
        or catalogue.get("catalogue_version") != "load-catalogue/v2"
        or not isinstance(catalogue.get("exercises"), Mapping)
        or not isinstance(catalogue.get("grid"), Mapping)
    ):
        return None, {
            "code": "catalogue_malformed",
            "message": "rust resolver returned a malformed load catalogue; omitted",
        }
    return dict(catalogue), None


@dataclass(frozen=True)
class SpinalWeek:
    """The core's final weekly spinal exposure for the emitted
    session (schema v27, issue #153): week, scaled cost including
    the session's final sets, effective cap and exposure mix.
    Finalisation renders the descriptive block and validation
    issue from these facts; Python never re-derives the week."""

    week: str
    cost: float
    cap: float
    mix: tuple[tuple[str, int], ...]


@dataclass(frozen=True)
class ConvertedSession:
    """A validated Rust result converted to prescription items + notes."""

    items: tuple[PrescriptionItem, ...]
    warnings: tuple[str, ...]
    assignment: tuple[tuple[str, str], ...]
    omitted_slots: tuple[dict[str, Any], ...]
    omitted_required_patterns: tuple[str, ...]
    assignment_details: tuple[dict[str, Any], ...]
    accessory_shape: dict[str, Any] | None
    top_set_note: dict[str, Any]
    pending_ratings: tuple[str, ...]
    candidate_pools: dict[str, list[str]]
    #: The core's verdict and figures for the session.
    verdict: Mapping[str, Any]
    #: The core's velocity-target choice per exercise id.
    velocity: dict[str, Mapping[str, Any]]
    choose_one: dict[str, str | None]
    volume_ledger: list[dict[str, Any]]
    time_estimate_minutes: float
    diagnostics: dict[str, Any]
    rust_warnings: tuple[dict[str, Any], ...]
    #: Note-parity programme outcomes from core diagnostics (#96).
    undulation_note: dict[str, Any]
    undulation_week: int | None
    under_mev_note: dict[str, Any]
    #: Load-reduction outcomes (schema v7, #96 PR A): notes in the
    #: Python shapes, and the three warnings separated from the
    #: general warning stream so the engine can re-insert each at
    #: the pipeline position its Python stage occupied.
    deload_note: dict[str, Any] | None = None
    deload_suggestion_note: dict[str, Any] | None = None
    #: Structured trigger evaluation as the adapter note shape
    #: (schema v23), including a failed reactive evaluation.
    deload_evaluation_note: dict[str, Any] | None = None
    per_lift_note: dict[str, Any] | None = None
    load_adjustment_applied: bool = False
    load_adjustment_warning: str | None = None
    deload_warning: str | None = None
    deload_suggestion_warning: str | None = None
    #: Back-flare/stack/trim outcomes (schema v8, #96 PR B): notes in
    #: the Python shapes, warnings separated so the engine inserts
    #: each at the pipeline position its Python stage occupied.
    back_flare_note: dict[str, Any] | None = None
    back_flare_warning: str | None = None
    load_stack_warning: str | None = None
    exposure_note: dict[str, Any] | None = None
    exposure_warnings: tuple[str, ...] = ()
    volume_note: dict[str, Any] | None = None
    volume_warnings: tuple[str, ...] = ()
    spinal_note: dict[str, Any] | None = None
    spinal_warning: str | None = None
    #: Final weekly spinal exposure of the emitted session
    #: (schema v27); always present on a resolved conversion.
    spinal_week: SpinalWeek | None = None
    #: Technique/minimum/time-fit outcomes (schema v9, #96 PR C):
    #: notes in the Python shapes, warnings separated so the
    #: engine inserts each at the pipeline position its Python
    #: stage occupied (deload warning between minimum and time).
    technique_note: dict[str, Any] | None = None
    technique_warning: str | None = None
    minimum_note: dict[str, Any] | None = None
    minimum_warning: str | None = None
    time_fit_note: dict[str, Any] | None = None
    time_fit_warning: str | None = None
    top_set_resize_warnings: tuple[str, ...] = ()
    #: Continuity calibration outcome (schema v14): note in the
    #: documented calibration note shape plus amended items, warning
    #: separated for pipeline re-insertion (after back-flare, before
    #: the load-stack cap, at the documented stage position), and
    #: whether any amended item actually reduced (fallback level).
    continuity_note: dict[str, Any] | None = None
    continuity_warning: str | None = None
    continuity_reduced: bool = False
    #: Accessory-only rescue outcome (schema v15): the core
    #: diagnostics row verbatim when applied, else None.
    accessory_only: dict[str, Any] | None = None
    #: Exercises the core held at the per-slot accessory cap in an
    #: explicitly requested accessory session (issue #155). The
    #: rescue reports its capped sets in `accessory_only` instead.
    accessory_capped: tuple[str, ...] = ()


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
    design_blockers = {"deload", "taper", "flare", "back_flare_hold"}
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
        reason_code, text = (
            "safety_override",
            "active injury preference: the lower-load lift is not "
            "top-set eligible, so the top set is waived",
        )
    elif isinstance(reason, str) and reason.startswith("adjustment_rir_bump_"):
        # Core withheld structure because the injury/per-lift bump
        # moved the effort target two or more steps (schema v7);
        # prose matches the Python reconcile note.
        steps = reason.removeprefix("adjustment_rir_bump_")
        reason_code = "blocked_by_design"
        text = (
            "per-lift adjustment/injury ceiling lowered the working "
            f"RIR by {steps} steps; straight sets"
        )
    else:
        reason_code = "blocked_by_design"
        text = str(reason or "top set not applied")
    return {"status": status, "reason_code": reason_code, "reason": text}


# Exclusion-reason vocabulary shared with the Python omission
# diagnostic (`generator._omission_diagnostic`): Rust reason -> the
# code the athlete-facing note counts. `dwell_cap` is not an omission
# cause (rotated out, still eligible) and `eligible` never appears.
# Mechanism, not policy: these maps translate between two reason
# vocabularies; the eligibility policy itself arrives in the exported
# document, and no threshold lives in the translation.
_OMISSION_CODE = {
    "pattern_disabled": "pattern_disabled",
    "pattern_not_permitted": "pattern_not_permitted",
    "constraint_veto": "constraint_veto",
    "injury_excluded": "active_injury",
    "cannot_do": "cannot_do",
    "will_do": "will_do_preference",
    "feels_bad": "feels_bad_preference",
}
_OMISSION_CAUSE = {
    "active_injury": "injury",
    "constraint_veto": "constraint",
    "will_do_preference": "preference",
    "feels_bad_preference": "preference",
    "unrated_pending_confirmation": "suitability",
    "unrated_excluded": "suitability",
    "cannot_do": "suitability",
    "pattern_not_permitted": "pattern",
    "pattern_disabled": "pattern_disabled",
}
_OMISSION_REASON = {
    "injury": "an active injury link excludes every otherwise eligible candidate",
    "constraint": "a recorded hard constraint excludes every candidate",
    "preference": "will-do/feels-bad preferences exclude every candidate",
    "suitability": "no candidate is rated can-do (or the unrated policy excludes them)",
    "pattern": "no candidate matches this slot's permitted patterns",
    "pattern_disabled": "every permitted pattern for this slot is disabled",
    "no_candidates": "no exercise is configured for this slot",
    "mixed": "no eligible candidate under the current constraints and preferences",
}


def _eligible_without_injury(
    slot: Mapping[str, Any], candidate: Mapping[str, Any], eligibility: Mapping[str, Any]
) -> bool:
    """Would this candidate be assignable with the injury link removed?

    Mirrors the Python diagnostic's causality test: injury is the
    cause only when an injury-excluded candidate would otherwise be
    automatic — not when it would still need confirmation or fail
    suitability/pattern/veto.
    """
    if candidate.get("pattern_disabled") or candidate.get("vetoed"):
        return False
    pattern = candidate.get("pattern")
    if pattern is None or pattern not in (slot.get("permitted_patterns") or []):
        return False
    suitability = candidate.get("suitability")
    if suitability is None:
        return not eligibility.get("require_can_do")
    return bool(
        suitability.get("can_do")
        and suitability.get("will_do")
        and not suitability.get("feels_bad")
    )


def _omitted_slot_rows(
    document: Mapping[str, Any],
    output: Mapping[str, Any],
    assigned: Mapping[str, str],
    facts_by_candidate: Mapping[tuple[str, str], Mapping[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Every omitted slot with Python-parity cause/reason/excluded counts.

    Omitted = not assigned and no eligible ordered pool (including an
    empty choose-one alternative whose sibling was chosen). A
    non-chosen alternative with eligible candidates is not omitted.
    Essential slots omitted by the accessory-only rescue are always
    rows, eligible pool or not, with the rescue as their reason.
    """
    diagnostics = output.get("diagnostics") or {}
    ordered = {
        str(row.get("slot_id")): list(row.get("entries") or [])
        for row in diagnostics.get("dwell_ordering") or []
        if isinstance(row, Mapping)
    }
    exclusions: dict[str, list[Mapping[str, Any]]] = {}
    for row in diagnostics.get("exclusions") or []:
        if isinstance(row, Mapping):
            exclusions.setdefault(str(row.get("slot_id")), []).append(row)
    eligibility = (document.get("settings") or {}).get("eligibility") or {}
    unrated_code = (
        "unrated_pending_confirmation"
        if eligibility.get("unrated_mode") == "confirm"
        else "unrated_excluded"
    )
    accessory = diagnostics.get("accessory_only") or {}
    rescue_omitted = (
        {str(slot_id) for slot_id in accessory.get("omitted_essential_slot_ids") or []}
        if accessory.get("applied")
        else set()
    )
    unshaped = set(
        (diagnostics.get("accessory_shape") or {}).get("omitted_slot_ids") or []
    )
    rows: list[dict[str, Any]] = []
    for slot in document.get("slots") or []:
        slot_id = str(slot["id"])
        if slot_id in assigned or slot_id in unshaped:
            continue
        if ordered.get(slot_id) and slot_id not in rescue_omitted:
            continue
        candidates = list(slot.get("candidates") or [])
        facts = facts_by_candidate or {}
        candidates = [
            {
                **candidate,
                **facts.get((slot_id, str(candidate.get("exercise_id"))), {}),
            }
            for candidate in candidates
        ]
        if not candidates:
            rows.append(
                {
                    "slot": slot_id,
                    "cause": "no_candidates",
                    "reason": _OMISSION_REASON["no_candidates"],
                    "excluded": {},
                }
            )
            continue
        excluded: dict[str, int] = {}
        for row in exclusions.get(slot_id, []):
            reason = str(row.get("reason") or "")
            code = unrated_code if reason == "unrated" else _OMISSION_CODE.get(reason)
            if code is None:  # dwell_cap / eligible: not omission causes
                continue
            excluded[code] = excluded.get(code, 0) + 1
        injury_causal = any(
            candidate.get("injury_excluded")
            and _eligible_without_injury(slot, candidate, eligibility)
            for candidate in candidates
        )
        if injury_causal:
            cause = "injury"
        else:
            groups = {
                _OMISSION_CAUSE[code]
                for code in excluded
                if code in _OMISSION_CAUSE and code != "active_injury"
            }
            cause = groups.pop() if len(groups) == 1 else "mixed"
        if slot_id in rescue_omitted:
            rows.append(
                {
                    "slot": slot_id,
                    "cause": cause,
                    "reason": (
                        "accessory-only fallback: no eligible main lift, "
                        "essential slots omitted"
                    ),
                    "excluded": dict(sorted(excluded.items())),
                }
            )
        else:
            rows.append(
                {
                    "slot": slot_id,
                    "cause": cause,
                    "reason": _OMISSION_REASON[cause],
                    "excluded": dict(sorted(excluded.items())),
                }
            )
    return rows


def _load_stack_warning(
    outcome: Mapping[str, Any], items: list[PrescriptionItem]
) -> str | None:
    """Stack-cap warning for items actually stamped in conversion.

    The core judges the cap from exported facts; an adapter-supplied
    load that turns out null/zero cannot be raised or stamped, so
    the warning names only items carrying the cap ref (the Python
    reducer likewise only warned for loads it actually raised).
    """
    capped = [str(exercise_id) for exercise_id in outcome.get("capped") or []]
    stamped = {
        item.exercise_id
        for item in items
        if "automatic_load_cap" in item.rationale_refs
    }
    named = [exercise_id for exercise_id in capped if exercise_id in stamped]
    if not named:
        return None
    floor = float(outcome.get("floor") or 0.0)
    return (
        f"automatic load stack capped at {(1.0 - floor) * 100:.0f}% reduction: "
        + ", ".join(named)
    )


def _back_flare_note(outcome: Any) -> dict[str, Any]:
    """Python `back_flare_review` note shape from the core outcome."""
    if not isinstance(outcome, Mapping):
        return {}
    return {
        "held": list(outcome.get("held") or []),
        "reviewed_unchanged": list(outcome.get("reviewed_unchanged") or []),
        "dose": list(outcome.get("dose") or []),
    }


def _exposure_note(outcome: Mapping[str, Any]) -> dict[str, Any]:
    """Python `exposure_trim` note shape, absent fields omitted."""
    if not outcome.get("enabled"):
        return {"enabled": False, "applied": False}
    note: dict[str, Any] = {
        "enabled": True,
        "applied": bool(outcome.get("applied")),
        "signal": outcome.get("signal"),
        "ratio": outcome.get("ratio"),
    }
    if outcome.get("signal") != "high":
        note["abstain"] = list(outcome.get("abstain") or [])
        return note
    if outcome.get("applied"):
        note["trimmed"] = list(outcome.get("trimmed") or [])
    else:
        note["reason"] = "no eligible accessory set"
    note["groups"] = [dict(row) for row in outcome.get("groups") or []]
    return note


def _volume_note(outcome: Mapping[str, Any]) -> dict[str, Any]:
    """Python `volume_management` note shape (reductions in trim order)."""
    if outcome.get("reason") == "cap_disabled":
        return {"applied": False, "reason": "cap disabled"}
    return {
        "applied": bool(outcome.get("applied")),
        "reductions": {
            str(row.get("exercise_id")): int(row.get("sets_removed") or 0)
            for row in outcome.get("reductions") or []
            if isinstance(row, Mapping)
        },
        "warning_count": int(outcome.get("warning_count") or 0),
    }


def _spinal_note(outcome: Mapping[str, Any]) -> dict[str, Any]:
    """Python `spinal_trim` note shape (`removed_slots` stays core-side)."""
    if outcome.get("applied"):
        return {
            "applied": True,
            "week": outcome.get("week"),
            "cap": outcome.get("cap"),
            "removed": list(outcome.get("removed") or []),
            "cost_before": outcome.get("cost_before"),
            "cost_after": outcome.get("cost_after"),
        }
    note: dict[str, Any] = {"applied": False}
    reason = outcome.get("reason")
    if reason == "no_non_essential_spinal_work":
        note["reason"] = "no non-essential spinal work"
    elif reason == "essential_overage":
        note["reason"] = "overage comes from essential lifts"
    note["week"] = outcome.get("week")
    note["cost"] = outcome.get("cost")
    note["cap"] = outcome.get("cap")
    return note


def _spinal_week(diagnostics: Mapping[str, Any]) -> SpinalWeek:
    """The core's final spinal week, required on a resolved output.

    Schema v27 states it in diagnostics; a missing or malformed
    fact fails the build clear rather than letting finalisation
    re-derive the week in Python (issue #153: no fallback, no
    hybrid)."""
    outcome = diagnostics.get("spinal_week")
    if not isinstance(outcome, Mapping):
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver output has no final spinal week",
            details={"rust_failure": "missing_spinal_week"},
        )
    week, cost, cap, mix = (
        outcome.get("week"), outcome.get("cost"),
        outcome.get("cap"), outcome.get("mix"),
    )
    if (
        not isinstance(week, str)
        or not isinstance(cost, (int, float)) or isinstance(cost, bool)
        or not isinstance(cap, (int, float)) or isinstance(cap, bool)
        or not isinstance(mix, list)
        or any(
            not isinstance(row, Mapping)
            or not isinstance(row.get("exercise_id"), str)
            or not isinstance(row.get("exposures"), int)
            or isinstance(row.get("exposures"), bool)
            for row in mix
        )
    ):
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver final spinal week is malformed",
            details={"rust_failure": "malformed_spinal_week"},
        )
    return SpinalWeek(
        week=week,
        cost=float(cost),
        cap=float(cap),
        mix=tuple(
            (str(row["exercise_id"]), int(row["exposures"])) for row in mix
        ),
    )


def _minimum_note(outcome: Any) -> dict[str, Any] | None:
    """Python `minimum_session` note shape (absent fields omitted)."""
    if not isinstance(outcome, Mapping):
        return None
    note = {
        key: outcome.get(key)
        for key in (
            "requested", "applied", "status", "reason",
            "target_minutes", "include_main", "accessories_only",
        )
    }
    for key in ("before_minutes", "after_minutes", "removed_sets", "removed_exercises"):
        if outcome.get(key) is not None:
            note[key] = outcome[key]
    return note


def _time_fit_note(outcome: Any) -> dict[str, Any] | None:
    """Python `time_fit` note shape (`removed_slots` stays core-side)."""
    if not isinstance(outcome, Mapping):
        return None
    note = {
        key: outcome.get(key)
        for key in (
            "target_minutes", "before_minutes", "after_minutes", "applied",
            "target_met", "status", "reason", "removed_sets",
            "trimmed_accessory_sets", "trimmed_essential_sets",
            "removed_exercises", "main_lifts_preserved",
            "main_lift_sets_reduced",
        )
    }
    note["target_source"] = "athlete_profile.max_session_minutes"
    return note


def _candidate_facts(
    output: Mapping[str, Any],
) -> dict[tuple[str, str], dict[str, Any]]:
    """Candidate facts returned by the Rust core, keyed by slot and exercise."""
    facts: dict[tuple[str, str], dict[str, Any]] = {}
    for row in ((output.get("adapter") or {}).get("candidates") or []):
        if not isinstance(row, Mapping):
            continue
        slot_id = str(row.get("slot_id") or "")
        exercise_id = str(row.get("exercise_id") or "")
        if slot_id and exercise_id:
            facts[(slot_id, exercise_id)] = dict(row)
    return facts


def _vbt_frame_result(frame: Mapping[str, Any]) -> vbt_calibration.CalibrationResult:
    """Rebuild the Python target objects from one Rust calibration frame."""
    params = dict(frame.get("params") or {})
    targets: list[vbt_calibration.CalibrationTarget] = []
    for row in frame.get("targets") or []:
        if not isinstance(row, Mapping):
            continue
        rir_band = row.get("rir_band") or (0, 0)
        targets.append(
            vbt_calibration.CalibrationTarget(
                exercise_id=str(row.get("exercise_id") or ""),
                scope=str(row.get("scope") or "none"),
                rep_count=int(row.get("rep_count") or 0),
                rir_band=(int(rir_band[0]), int(rir_band[1])),
                velocity_median=row.get("velocity_median"),
                velocity_low=row.get("velocity_low"),
                velocity_high=row.get("velocity_high"),
                n_sets=int(row.get("n_sets") or 0),
                n_sessions=int(row.get("n_sessions") or 0),
                velocity_mad=row.get("velocity_mad"),
                vbt_family=row.get("vbt_family"),
                source=str(row.get("source") or "computed"),
                method_version=str(row.get("method_version") or ""),
                params=params,
                velocity_slope=row.get("velocity_slope"),
                velocity_intercept=row.get("velocity_intercept"),
                velocity_rir_coef=row.get("velocity_rir_coef"),
                velocity_residual_mad=row.get("velocity_residual_mad"),
                load_min=row.get("load_min"),
                load_max=row.get("load_max"),
                fit_method=str(row.get("fit_method") or "median"),
                velocity_rep_coef=row.get("velocity_rep_coef"),
                reps_min=row.get("reps_min"),
                reps_max=row.get("reps_max"),
                velocity_r2=row.get("velocity_r2"),
                fit_quality=row.get("fit_quality"),
                median_rir_matched=bool(row.get("median_rir_matched")),
                window_start=row.get("window_start"),
            )
        )
    notes: dict[tuple[str, int], dict[str, Any]] = {}
    for row in frame.get("notes") or []:
        if not isinstance(row, Mapping):
            continue
        key = (str(row.get("exercise_id") or ""), int(row.get("rep_count") or 0))
        notes[key] = {
            key_name: value
            for key_name, value in row.items()
            if key_name not in ("exercise_id", "rep_count")
        }
    return vbt_calibration.CalibrationResult(
        targets=targets,
        excluded={str(key): int(value) for key, value in (frame.get("excluded") or {}).items()},
        params=params,
        notes=notes,
    )


def vbt_result_from_calibration(
    calibration: Mapping[str, Any],
) -> vbt_calibration.CalibrationResult | vbt_calibration.RecentCalibration | None:
    """Build the Python VBT result object from a Rust calibration payload."""
    full = calibration.get("full")
    if not isinstance(full, Mapping):
        return None
    full_result = _vbt_frame_result(full)
    recent = calibration.get("recent")
    if isinstance(recent, Mapping):
        return vbt_calibration.RecentCalibration(
            _vbt_frame_result(recent),
            full_result,
            int(calibration.get("window_days") or 0),
        )
    return full_result


def vbt_result_from_output(
    output: Mapping[str, Any],
) -> vbt_calibration.CalibrationResult | vbt_calibration.RecentCalibration | None:
    """The calibration the core already computed for its VBT component."""
    adapter = output.get("adapter") or {}
    calibration = adapter.get("vbt") if isinstance(adapter, Mapping) else None
    if not isinstance(calibration, Mapping):
        return None
    return vbt_result_from_calibration(calibration)


def convert(
    document: Mapping[str, Any],
    output: Mapping[str, Any],
    *,
    item_builder: ItemBuilder,
    require_can_do: bool,
) -> ConvertedSession:
    """Convert a resolved Rust output into prescription items.

    The core is the training-decision authority. It returns the
    candidate facts conversion needs alongside the assignment, so this
    adapter does not re-derive eligibility, load facts or VBT values.
    A typed infeasibility still raises `ResolverBuildError`.
    """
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
                "accessory_only": bool(
                    ((output.get("diagnostics") or {}).get("accessory_only") or {}).get(
                        "applied"
                    )
                ),
            },
        )
    if output.get("status") != "resolved":
        raise ResolverBuildError(
            "final_integrity",
            f"rust resolver returned unknown status {output.get('status')!r}",
            details={"rust_failure": "unknown_status"},
        )

    slots = {str(slot["id"]): slot for slot in document.get("slots") or []}
    facts_by_candidate = _candidate_facts(output)
    warnings: list[str] = []
    items: list[PrescriptionItem] = []
    accessory_capped: list[str] = []
    explicit_accessory = bool(
        ((document.get("session_fit") or {}).get("minimum") or {}).get(
            "accessories_only"
        )
    )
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
        fact = facts_by_candidate.get((slot_id, exercise_id), {})
        candidate = {**candidate, **fact}
        if require_can_do and candidate.get("suitability") is None:
            pending.append(exercise_id)
        # The builder sees the final shape (DUP reps, under-MEV and
        # accessory-fill sets) so item provenance is built for the
        # prescribed scheme; the core-decided load overlays it for
        # every shape (schema v15), never an adapter-solved load.
        effective_slot = {
            **slot,
            "scheme": {
                **(slot.get("scheme") or {}),
                "sets": int(entry["sets"]),
                "reps_low": int(entry["reps_low"]),
                "reps_high": int(entry["reps_high"]),
            },
            "candidates": [
                {
                    **candidate,
                    **facts_by_candidate.get(
                        (slot_id, str(candidate.get("exercise_id"))), {},
                    ),
                }
                for candidate in slot.get("candidates") or []
            ],
        }
        item, item_warnings = item_builder(effective_slot, exercise_id, order_index)
        warnings.extend(item_warnings)
        item = _apply_rust_entry(
            item, slot, candidate, entry,
            stack_floor=float(
                ((output.get("diagnostics") or {}).get("load_stack") or {}).get(
                    "floor"
                )
                or 0.0
            ),
        )
        if explicit_accessory and int(entry.get("accessory_capped_sets") or 0) > 0:
            accessory_capped.append(item.exercise_id)
            if "MOD-MIN-001" not in item.rationale_refs:
                item = replace(
                    item, rationale_refs=(*item.rationale_refs, "MOD-MIN-001"),
                )
        items.append(item)
        if slot.get("role") == "main":
            top_set_note = _top_set_note(entry.get("top_set"))

    rust_warnings = tuple(
        dict(warning) for warning in output.get("warnings") or []
        if isinstance(warning, Mapping)
    )
    # Load-reduction warnings travel separately: the engine inserts
    # each where its Python stage sat (injury/per-lift after
    # conversion, deload after minimum session, suggestion last),
    # preserving warning order parity.
    reduction_warnings: dict[str, str] = {}
    trim_warnings: dict[str, list[str]] = {}
    for warning in rust_warnings:
        code = str(warning.get("code") or "")
        message = str(warning.get("message") or code)
        if code in (
            "load_adjustment",
            "back_flare", "continuity", "load_stack_cap", "exposure_trim",
            "volume_cap_over_mrv", "volume_cap", "spinal_trim",
            "technique_throttle", "minimum_session", "time_fit",
            "top_set_resize",
        ):
            reduction_warnings.setdefault(code, message)
            trim_warnings.setdefault(code, []).append(message)
            continue
        if code == "unknown_load_basis":
            # The Python item builder already warned for the null load it
            # handled; a second copy would only duplicate it.
            continue
        # Omitted-slot/relaxation warnings are carried, never dropped:
        # the athlete sees which slot the session lost and why.
        warnings.append(message)

    assigned = dict(assignment)
    omitted = _omitted_slot_rows(
        document, output, assigned, facts_by_candidate=facts_by_candidate
    )
    # Candidate pools are the eligible dwell-ordered pools from
    # diagnostics (Python parity), not the raw input pools: excluded
    # candidates are not alternatives. Slots with no ordered pool are
    # omitted from the map; non-chosen choose-one alternatives with an
    # eligible pool are included.
    candidate_pools = {
        str(row.get("slot_id")): [
            str(entry.get("exercise_id"))
            for entry in sorted(
                row.get("entries") or [],
                key=lambda entry: int(entry.get("rank") or 0),
            )
            if isinstance(entry, Mapping)
        ]
        for row in (output.get("diagnostics") or {}).get("dwell_ordering") or []
        if isinstance(row, Mapping) and row.get("entries")
    }
    choose_one = {
        str(group["id"]): next(
            (slot_id for slot_id in group.get("slot_ids") or [] if slot_id in assigned),
            None,
        )
        for group in document.get("choose_one_groups") or []
    }
    candidates_by_slot = {
        str(slot["id"]): {
            str(c.get("exercise_id")): {
                **c,
                **facts_by_candidate.get(
                    (str(slot["id"]), str(c.get("exercise_id"))), {}
                ),
            }
            for c in slot.get("candidates") or []
        }
        for slot in document.get("slots") or []
    }
    assignment_details = tuple(
        {
            "slot_id": str(entry.get("slot_id")),
            "exercise_id": str(entry.get("exercise_id")),
            "load_fact": dict(

                    candidates_by_slot.get(str(entry.get("slot_id")), {}).get(
                        str(entry.get("exercise_id")), {}
                    ).get("load_fact")
                    or {}

            ),
            "accessory_fill_sets": entry.get("accessory_fill_sets"),
            "accessory_capped_sets": entry.get("accessory_capped_sets"),
            "modifier_reasons": list(entry.get("modifier_reasons") or []),
            "load_unknown_reason": entry.get("load_unknown_reason"),
            "adjusted_e1rm_kg": entry.get("adjusted_e1rm_kg"),
            "effective_rir": entry.get("effective_rir"),
            "sets": entry.get("sets"),
            "reps_low": entry.get("reps_low"),
            "reps_high": entry.get("reps_high"),
            "dup_scheme_name": entry.get("dup_scheme_name"),
            "under_mev_added_sets": entry.get("under_mev_added_sets"),
            "load_reduction": dict(entry.get("load_reduction") or {}),
            "flare_state": entry.get("flare_state"),
            "dose": entry.get("dose"),
            "load_stack_capped": bool(entry.get("load_stack_capped")),
            "load_kg": entry.get("load_kg"),
        }
        for entry in output.get("assignment") or []
        if isinstance(entry, Mapping)
    )
    diagnostics = output.get("diagnostics") or {}
    undulation_outcome = diagnostics.get("undulation") or {}
    undulation_note = {
        str(row.get("layer")): str(row.get("scheme_name"))
        for row in undulation_outcome.get("plan") or []
        if isinstance(row, Mapping)
    }
    under_outcome = diagnostics.get("under_mev") or {}
    if under_outcome.get("changes") or under_outcome.get("injury_blocked"):
        under_mev_note: dict[str, Any] = {
            "applied": bool(under_outcome.get("applied")),
            "changes": list(under_outcome.get("changes") or []),
            "exercise_ids": list(under_outcome.get("exercise_ids") or []),
            "injury_blocked": [
                dict(row) for row in under_outcome.get("injury_blocked") or []
            ],
        }
    elif (document.get("under_mev") or {}).get("enabled"):
        # Enabled but nothing under / every group blocked without an
        # injury note: keep the Python note shape, with the core's
        # documented blocks additive for reconstruction.
        under_mev_note = {
            "applied": False,
            "changes": [],
            "exercise_ids": [],
            "injury_blocked": [],
        }
        if under_outcome.get("blocked"):
            under_mev_note["blocked"] = [
                dict(row) for row in under_outcome.get("blocked") or []
            ]
    else:
        under_mev_note = {"applied": False}
    deload_outcome = diagnostics.get("deload")
    suggestion_outcome = diagnostics.get("deload_suggestion")
    # Deload copy is adapter-composed from the core's structured
    # outcome (schema v23): the same composers the flag-off path
    # uses, fed by the document's resolved arithmetic config.
    deload_cfg_raw = (document.get("deload") or {}).get("config") or {}
    deload_cfg = deload_feature.DeloadConfig(
        set_reduction=int(deload_cfg_raw.get("set_reduction") or 0),
        minimum_sets=int(deload_cfg_raw.get("minimum_sets") or 1),
        include_essential=bool(deload_cfg_raw.get("include_essential")),
        load_multiplier=float(deload_cfg_raw.get("load_multiplier") or 1.0),
        rir_add=int(deload_cfg_raw.get("rir_add") or 0),
        primary_rir_cap=int(deload_cfg_raw.get("primary_rir_cap") or 0),
    )
    applied_decision = (
        deload_feature.decision_from_outcome(deload_outcome)
        if isinstance(deload_outcome, Mapping) else None
    )
    deload_note = (
        prescribe_deload.deload_note(
            applied_decision, deload_cfg,
            items_changed_sets=int(deload_outcome.get("items_changed_sets") or 0),
            items_changed_loads=int(deload_outcome.get("items_changed_loads") or 0),
            rir_capped=int(deload_outcome.get("rir_capped") or 0),
        )
        if applied_decision is not None
        and isinstance(deload_outcome, Mapping) else None
    )
    deload_warning = (
        prescribe_deload.deload_warning(applied_decision, deload_cfg)
        if applied_decision is not None else None
    )
    suggestion_note = None
    suggestion_warning = None
    if isinstance(suggestion_outcome, Mapping):
        scheduled_event = deload_feature.suggestion_decision_from_outcome(
            suggestion_outcome
        )
        reactive_in_force = (
            applied_decision
            if applied_decision is not None
            and applied_decision.trigger in ("reactive", "reactive_local")
            else None
        )
        suggestion_text = deload_feature.suggestion_copy(
            scheduled_event, reactive_in_force, config=deload_cfg,
        )
        suggestion_note = {
            "trigger": scheduled_event.trigger,
            "reason": suggestion_text,
            "block_week": scheduled_event.block_week,
            "applied": False,
        }
        suggestion_warning = prescribe_deload.suggestion_warning(suggestion_text)
    evaluation_note = deload_feature.evaluation_note_from_outcome(
        diagnostics.get("deload_evaluation")
    )
    load_adjustment_outcome = diagnostics.get("load_adjustment") or {}
    continuity_outcome = diagnostics.get("continuity") or {}
    continuity_note = {
        "n_total": int(continuity_outcome.get("n_total") or 0),
        "applied": bool(continuity_outcome.get("applied")),
        "note": str(continuity_outcome.get("note") or ""),
        "bands": {
            band: dict(row)
            for band, row in (continuity_outcome.get("bands") or {}).items()
            if isinstance(row, Mapping)
        },
        "items": [
            dict(row)
            for row in continuity_outcome.get("items") or []
            if isinstance(row, Mapping)
        ],
    }
    velocity = {
        str(entry["exercise_id"]): entry["velocity"]
        for entry in output.get("assignment") or []
        if entry.get("velocity")
    }
    verdict = output.get("verdict")
    if not isinstance(verdict, Mapping):
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver output has no verdict",
            details={"rust_failure": "missing_verdict"},
        )
    slot_intensities = verdict.get("intensities") or {}
    for position, (slot_id, _exercise_id) in enumerate(assignment):
        items[position] = replace(items[position], intensity=slot_intensities.get(slot_id))
    return ConvertedSession(
        velocity=velocity,
        verdict=verdict,
        items=tuple(items),
        warnings=tuple(dict.fromkeys(warnings)),
        assignment=tuple(assignment),
        omitted_slots=tuple(omitted),
        omitted_required_patterns=tuple(
            str(pattern)
            for pattern in output.get("omitted_required_patterns") or []
        ),
        assignment_details=assignment_details,
        accessory_shape=(
            dict(diagnostics["accessory_shape"])
            if diagnostics.get("accessory_shape") else None
        ),
        top_set_note=top_set_note or _top_set_note(None),
        pending_ratings=tuple(sorted(set(pending))),
        candidate_pools=candidate_pools,
        choose_one=choose_one,
        volume_ledger=[dict(row) for row in output.get("volume_ledger") or []],
        time_estimate_minutes=float(output.get("time_estimate_minutes") or 0.0),
        diagnostics=dict(output.get("diagnostics") or {}),
        rust_warnings=rust_warnings,
        undulation_note=undulation_note,
        undulation_week=(
            int(undulation_outcome["cycle_week"])
            if undulation_outcome.get("cycle_week") is not None
            else None
        ),
        under_mev_note=under_mev_note,
        deload_note=deload_note,
        deload_suggestion_note=suggestion_note,
        deload_evaluation_note=evaluation_note,
        per_lift_note=dict(load_adjustment_outcome.get("per_lift") or {}),
        load_adjustment_applied=bool(load_adjustment_outcome.get("applied")),
        load_adjustment_warning=reduction_warnings.get("load_adjustment"),
        deload_warning=deload_warning,
        deload_suggestion_warning=suggestion_warning,
        back_flare_note=_back_flare_note(diagnostics.get("back_flare")),
        back_flare_warning=reduction_warnings.get("back_flare"),
        load_stack_warning=_load_stack_warning(
            diagnostics.get("load_stack") or {}, items
        ),
        exposure_note=_exposure_note(
            (diagnostics.get("trims") or {}).get("exposure") or {}
        ),
        exposure_warnings=tuple(trim_warnings.get("exposure_trim") or ()),
        volume_note=_volume_note((diagnostics.get("trims") or {}).get("mrv") or {}),
        volume_warnings=tuple(
            (trim_warnings.get("volume_cap_over_mrv") or [])
            + (trim_warnings.get("volume_cap") or [])
        ),
        spinal_note=_spinal_note(
            (diagnostics.get("trims") or {}).get("spinal") or {}
        ),
        spinal_warning=reduction_warnings.get("spinal_trim"),
        spinal_week=_spinal_week(diagnostics),
        technique_note=(
            dict(diagnostics["technique"])
            if isinstance(diagnostics.get("technique"), Mapping)
            else None
        ),
        technique_warning=reduction_warnings.get("technique_throttle"),
        minimum_note=_minimum_note(diagnostics.get("minimum")),
        minimum_warning=reduction_warnings.get("minimum_session"),
        time_fit_note=_time_fit_note(diagnostics.get("time_fit")),
        time_fit_warning=reduction_warnings.get("time_fit"),
        top_set_resize_warnings=tuple(trim_warnings.get("top_set_resize") or ()),
        continuity_note=continuity_note,
        continuity_warning=reduction_warnings.get("continuity"),
        continuity_reduced=any(
            float(row.get("factor") or 1.0) < 1.0
            for row in continuity_note["items"]
        ),
        accessory_only=(
            dict(diagnostics["accessory_only"])
            if isinstance(diagnostics.get("accessory_only"), Mapping)
            and diagnostics["accessory_only"].get("applied")
            else None
        ),
        accessory_capped=tuple(accessory_capped),
    )


def _warmup_settings_document(ramp) -> dict[str, Any]:
    return {
        "enabled": bool(ramp.enabled),
        "percents": [float(p) for p in ramp.percents],
        "reps": [int(r) for r in ramp.reps],
        "bar_kg": float(ramp.bar_kg),
        "bar_reps": int(ramp.bar_reps),
        "apply_to_essential": bool(ramp.apply_to_essential),
    }


def plan_item_warmups(
    conn, *, for_date: str, items: Sequence[Mapping[str, Any]]
) -> list[list[dict[str, Any]]]:
    """The core's warm-up payload for each edited plan item (`--plan-only`).

    The items are read, never changed.
    """
    resolved = settings_profile.feature_settings(conn, for_date)
    settings = ResolverSettings.load(conn, for_date)
    ramp = resolved.warmup
    facts = []
    for item in items:
        group_loads = [
            float(group["load_kg"]) for group in item.get("set_groups") or []
            if group.get("load_kg") is not None
        ]
        facts.append({
            "essential": bool(item.get("essential")),
            "load_increment_kg": item.get("rounding_increment_kg"),
            "load_kg": item.get("load_kg"),
            "group_loads": group_loads,
        })
    output = _run_rust_process(
        settings.rust_cli_path,
        settings.rust_timeout_seconds,
        {
            "schema_version": rust_export.SCHEMA_VERSION,
            "warmup": _warmup_settings_document(ramp),
            "items": facts,
            "review": None,
        },
        "--plan-only",
    )
    answers = output.get("warmups")
    if not isinstance(answers, list) or len(answers) != len(facts):
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver CLI did not answer every edited item with warm-ups",
        )
    payloads = []
    for fact, answer in zip(facts, answers, strict=True):
        loads = fact["group_loads"] or [fact["load_kg"] or 0.0]
        payloads.append([
            {"percent": rung.percent, "reps": rung.reps, "load_kg": rung.load_kg}
            for rung in _warmup_sets({"warmups": answer}, float(max(loads)))
        ])
    return payloads


def plan_review(
    conn, *, for_date: str, items: Sequence[Mapping[str, Any]]
) -> Mapping[str, Any]:
    """The core's vetoes, minutes and intensities for an amended plan (`--plan-only`)."""
    settings = ResolverSettings.load(conn, for_date)
    config = gather.load_config_bundle()
    ramp = settings_profile.feature_settings(conn, for_date).warmup
    output = _run_rust_process(
        settings.rust_cli_path,
        settings.rust_timeout_seconds,
        {
            "schema_version": rust_export.SCHEMA_VERSION,
            "warmup": _warmup_settings_document(ramp),
            "items": [],
            "review": rust_export.build_plan_review_facts(
                conn, for_date=for_date, items=items,
                config=config, taxonomy=exercises.taxonomy(),
            ),
        },
        "--plan-only",
    )
    review = output.get("review")
    if not isinstance(review, Mapping) or len(review.get("intensities") or []) != len(items):
        raise ResolverBuildError(
            "final_integrity",
            "rust resolver CLI did not review the amended plan",
        )
    return review


def _warmup_sets(entry: Mapping[str, Any], heaviest: float) -> tuple[WarmupSet, ...]:
    """Convert typed warm-up rungs, validating the stated kind.

    Schema v11 rungs carry `rir: "warm_up"` — the kind stated,
    never a number. Conversion checks it (defence in depth so a rung that is not
    a warm-up can never be silently carried as one) and drops it:
    `WarmupSet` has no RIR field, and the stored RIR 6 sentinel
    (DEC-RIR-01/05) is stamped downstream at the storage/logging
    boundary only.
    """
    rungs: list[WarmupSet] = []
    for warmup in entry.get("warmups") or []:
        if warmup.get("rir") != "warm_up":
            raise ResolverBuildError(
                "final_integrity",
                "rust resolver warm-up rung does not state rir "
                f"'warm_up': {warmup.get('rir')!r}",
                details={"rust_failure": "validity"},
            )
        rungs.append(
            WarmupSet(
                percent=(
                    round(float(warmup["load_kg"]) / heaviest, 3)
                    if heaviest > 0
                    else 0.0
                ),
                reps=int(warmup["reps"]),
                load_kg=float(warmup["load_kg"]),
            )
        )
    return tuple(rungs)

def _apply_rust_entry(
    item: PrescriptionItem,
    slot: Mapping[str, Any],
    candidate: Mapping[str, Any],
    entry: Mapping[str, Any],
    *,
    stack_floor: float = 0.0,
) -> PrescriptionItem:
    """Overlay the Rust-solved facts on the Python-built item.

    Rust owns selection, the load for every shape (e1RM-solved, or
    the validated supplied base scaled by the core-decided modifier
    ratio — schema v15), the effective RIR, the top-set/back-off
    groups, the warm-up ramp and the reduction/trim stages.
    The adapter owns only item provenance (increment, reps unit, effort
    model, e1RM reference). A core null load is an explicit
    unknown: the builder's load never resurrects it, and no load
    is scaled here — scaling already happened in the core.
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
    warmups = _warmup_sets(entry, heaviest)
    dose = entry.get("dose")
    stack_capped = bool(entry.get("load_stack_capped"))
    adjusted_e1rm = entry.get("adjusted_e1rm_kg")
    basis = candidate.get("e1rm_basis") or {}
    basis_kg = basis.get("kg")
    reduction = entry.get("load_reduction") or {}
    fact = candidate.get("load_fact") or {}
    if (
        rust_load is not None
        and fact.get("kind") == "e1rm"
        and adjusted_e1rm is not None
        and basis_kg
    ):
        # Core-solved: adjusted/basis already carries flare/
        # continuity, the injury/per-lift factor and the deload
        # ratio (most-restrictive, never squared).
        load_factor = float(adjusted_e1rm) / float(basis_kg)
    else:
        # Supplied load: continuity, the injury/per-lift factor
        # and the deload ratio scaled the validated base in the
        # core; the factor record follows the same stages.
        load_factor = (
            item.load_factor
            * float(reduction.get("continuity_factor") or 1.0)
            * float(reduction.get("factor") or 1.0)
            * float(reduction.get("deload_load_ratio") or 1.0)
        )

    updates: dict[str, Any] = {
        "sets": int(entry["sets"]),
        "reps_low": int(entry["reps_low"]),
        "reps_high": int(entry["reps_high"]),
        "essential": bool(slot.get("essential")),
        "rest_s": scheme.get("rest_seconds"),
        "set_groups": groups,
        # The ramp Rust computed from the heaviest group; each rung
        # stated its kind as typed "warm_up" (validated in
        # _warmup_sets), and downstream storage/logging stamps the
        # RIR 6 sentinel (DEC-RIR-01/05) like any Python ramp. The
        # sentinel exists only at that boundary, never here.
        # The core ramp is exact for the core-decided load (empty
        # at a zero/unknown load); a builder ramp for a load the
        # core did not decide must not resurrect.
        "warmup": warmups,
        "load_factor": load_factor,
        "flare": str(entry.get("flare_state") or "none"),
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
        # Dose basis follows the typed ceiling (schema v10):
        # bodyweight dose is bodyweight_total, added-kg dose is
        # external; no float equality decodes a sentinel.
        updates["load_basis"] = (
            "bodyweight_total"
            if (
                isinstance(dose, Mapping) and dose.get("kind") == "bodyweight"
            )
            or (candidate.get("bodyweight") and float(rust_load) == 0.0)
            else "external"
        )
    else:
        # Explicit unknown: never the builder's load, never
        # invented. The typed reason names why; the final
        # effective RIR still applies to RIR work.
        updates["load_kg"] = None
        updates["set_groups"] = ()
        reason = str(entry.get("load_unknown_reason") or "unknown")
        updates["unknown_load_reason"] = (
            item.unknown_load_reason
            if item.unknown_load_reason and reason in item.unknown_load_reason
            else f"{item.exercise_id}: load unknown ({reason}); not invented"
        )
        if entry.get("effective_rir") is not None and item.effort_model == "rir":
            updates["rir_target"] = int(entry["effective_rir"])
    # Automatic load-stack cap stamp (schema v8): the core raised
    # the cumulative factor to the YAML floor. Only an item with an
    # actual positive load is stamped (factor + ref); a null/zero
    # load cannot be raised, and the warning is filtered the same way.
    final_load = updates.get("load_kg", item.load_kg)
    stack_stamped = bool(
        stack_capped and final_load not in (None, 0, 0.0) and stack_floor > 0
    )
    if stack_stamped:
        updates["load_factor"] = float(stack_floor)
    # Technique cap stamp (schema v9): the core recorded the
    # target cumulative factor when the throttle changed the
    # item through its load branch, exactly as the Python
    # throttle recorded it. It wins over the stack floor: the
    # throttle ran after the cap and may go below it.
    if reduction.get("technique_factor") is not None:
        updates["load_factor"] = float(reduction["technique_factor"])
    refs = item.rationale_refs
    if int(entry.get("under_mev_added_sets") or 0) > 0 and "MOD-VOL-002" not in refs:
        refs = refs + ("MOD-VOL-002",)
    for ref in reduction.get("rationale_refs") or []:
        if str(ref) == "automatic_load_cap" and not stack_stamped:
            continue
        if str(ref) not in refs:
            refs = refs + (str(ref),)
    if refs != item.rationale_refs:
        updates["rationale_refs"] = refs
    return replace(item, **updates)

def input_hash(document: Mapping[str, Any], assignment: tuple[tuple[str, str], ...]) -> str:
    """Audit fingerprint of the exact Rust input document + assignment.

    The document carries history-derived facts; only its hash is stored.
    The seed travels inside the document, so the hash moves with it. The
    document is plain JSON (the same one the CLI receives), so the C
    encoder with sorted keys is a stable body; nothing else is accepted.
    """
    payload = {
        "fingerprint_version": FINGERPRINT_VERSION,
        "document": document,
        "assignment": [list(pair) for pair in assignment],
    }
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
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
    details_by_slot = {
        str(row.get("slot_id")): row for row in converted.assignment_details
    }
    for slot_id, exercise_id in converted.assignment:
        slot = slots_by_id[slot_id]
        scheme = slot.get("scheme") or {}
        detail = details_by_slot.get(slot_id) or {}
        snapshot_slots.append(
            {
                "id": slot_id,
                "exercise_id": exercise_id,
                # Final shape: DUP reps and under-MEV sets (#96), not
                # the template scheme the slot started from.
                "sets": int(detail.get("sets") or scheme["sets"]),
                "reps_low": int(detail.get("reps_low") or scheme["reps_low"]),
                "reps_high": int(detail.get("reps_high") or scheme["reps_high"]),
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
        # Full diagnostics parity (issue #88): everything needed to
        # reconstruct exclusions, dwell order, search and quality from
        # the persisted snapshot. The input document itself is not
        # persisted (history-derived; only its hash travels).
        "diagnostics": {
            "exclusions": converted.diagnostics.get("exclusions") or [],
            "dwell_ordering": converted.diagnostics.get("dwell_ordering") or [],
            "search_order": converted.diagnostics.get("search_order") or [],
            "search": converted.diagnostics.get("search") or {},
            "limitations": converted.diagnostics.get("limitations") or [],
            "quality_key": converted.diagnostics.get("quality_key"),
            "undulation": converted.diagnostics.get("undulation"),
            "under_mev": converted.diagnostics.get("under_mev"),
            "deload": converted.diagnostics.get("deload"),
            "deload_suggestion": converted.diagnostics.get("deload_suggestion"),
            "deload_evaluation": converted.diagnostics.get("deload_evaluation"),
            "load_adjustment": converted.diagnostics.get("load_adjustment"),
            "back_flare": converted.diagnostics.get("back_flare"),
            "load_stack": converted.diagnostics.get("load_stack"),
            "trims": converted.diagnostics.get("trims"),
            "spinal_week": converted.diagnostics.get("spinal_week"),
            "technique": converted.diagnostics.get("technique"),
            "minimum": converted.diagnostics.get("minimum"),
            "time_fit": converted.diagnostics.get("time_fit"),
            "continuity": converted.diagnostics.get("continuity"),
            "accessory_only": converted.diagnostics.get("accessory_only"),
        },
        "assignment_details": [dict(row) for row in converted.assignment_details],
        "omitted_slots": [dict(row) for row in converted.omitted_slots],
        "omitted_required_patterns": list(converted.omitted_required_patterns),
    }
    generated_session = {
        "choose_one": converted.choose_one,
        "for_date": for_date,
        "session_type": session_type,
        "assignment": dict(converted.assignment),
        "assignment_order": [list(pair) for pair in converted.assignment],
        "seed": int(seed),
        "seed_source": seed_source,
        "slots": snapshot_slots,
        "template_digest": template_digest,
        "policy_digest": policy_digest,
        "catalogue_digest": catalogue_digest,
        "input_hash": digest,
        "fingerprint_version": FINGERPRINT_VERSION,
        "fingerprint_scope": "rust resolver input document and assignment",
        "candidate_pools": converted.candidate_pools,
        "dwell_ordering": converted.diagnostics.get("dwell_ordering") or [],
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
        "seed": int(seed),
        "seed_source": seed_source,
        "slots": snapshot_slots,
        "template_digest": template_digest,
        "policy_digest": policy_digest,
        "catalogue_digest": catalogue_digest,
        "input_hash": digest,
        "fingerprint_version": FINGERPRINT_VERSION,
        "fingerprint_scope": "rust resolver input document and assignment",
        "candidate_pools": converted.candidate_pools,
        "dwell_ordering": converted.diagnostics.get("dwell_ordering") or [],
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
        "accessory_only": (generated.get("rust") or {})
        .get("diagnostics", {})
        .get("accessory_only"),
        "omitted_slots": (generated.get("rust") or {}).get("omitted_slots") or [],
        "choices": choices,
        "beam": metadata.get("beam"),
        "policy_digest": metadata.get("policy_digest"),
        "catalogue_digest": metadata.get("catalogue_digest"),
        "template_digest": metadata.get("template_digest"),
        "input_hash": metadata.get("input_hash"),
        "seed": metadata.get("seed"),
        "seed_source": metadata.get("seed_source"),
        "dwell_ordering": metadata.get("dwell_ordering") or [],
    }


# ---------------------------------------------------------------------------
# Forced substitution / addition (issue #88 part B)
# ---------------------------------------------------------------------------

#: Provenance ref stamped on every Rust-resolved amended item, so the
#: plan record says which solver produced the load.
FORCED_REF = "rust_forced_substitution"


def _forced_ineligible(exercise_id: str, reason: str, detail: str) -> ResolverBuildError:
    return ResolverBuildError(
        "assignment_search",
        f"rust resolver cannot substitute {exercise_id}: {detail}; "
        "choose another exercise or disable the Rust resolver in "
        "Settings -> Resolver -> Rust resolver to use the Python resolver",
        details={
            "rust_failure": "forced_ineligible",
            "reason": reason,
            "exercise_id": exercise_id,
        },
    )


def _forced_invalid_fact(
    exercise_id: str, shape: str, detail: str
) -> ResolverBuildError:
    """Invalid/unsupported load fact: fail clearly, never hybrid.

    Every supported shape (bodyweight, power/quality-stop, double
    progression, time-based, not-loadable, latest-load reuse,
    explicit unknown) reaches the core as a typed load fact the
    core validates and applies modifiers to. A fact that does not
    validate refuses here naming the shape and the inconsistency —
    no adapter-solved load bypasses the core, and the amendment
    layer maps the refusal to 409.
    """
    return ResolverBuildError(
        "assignment_search",
        f"rust resolver cannot substitute {exercise_id}: invalid "
        f"load fact ({shape}): {detail}; choose another exercise or "
        "disable the Rust resolver in Settings -> Resolver -> Rust "
        "resolver to use the Python resolver",
        details={
            "rust_failure": "forced_invalid_load_fact",
            "reason": "invalid_load_fact",
            "shape": shape,
            "exercise_id": exercise_id,
        },
    )


#: Athlete-actionable wording per core exclusion reason for a
#: refused forced substitution. The core's typed reason (and its
#: detail, where it carries one) is the authority; this map only
#: translates it, it does not re-judge eligibility.
_FORCED_REASON_DETAIL = {
    "pattern_disabled": "its pattern is disabled",
    "pattern_not_permitted": "its pattern is not permitted for this slot",
    "constraint_veto": "a recorded hard constraint vetoes it",
    "injury_excluded": "an active injury link excludes it",
    "unrated": "it is unrated and can-do is required",
    "cannot_do": "it is rated cannot-do",
    "will_do": "it is rated will-not-do",
    "feels_bad": "it is rated feels-bad",
}


def _forced_refusal(
    output: Mapping[str, Any], slot_id: str, exercise_id: str,
    candidate: Mapping[str, Any],
) -> ResolverBuildError | None:
    """Map the core's typed exclusion for a forced pick, if it refused.

    No adapter pre-validation (issue #98 PR 2): the core runs
    first and its diagnostics exclusion is the typed reason. An
    eligible pick the core still could not place has an unknown
    spinal cost (search-pruned, never assumed zero); anything
    else is the generic omission failure the caller raises.
    """
    for row in (output.get("diagnostics") or {}).get("exclusions") or []:
        if not isinstance(row, Mapping):
            continue
        if row.get("slot_id") != slot_id or row.get("exercise_id") != exercise_id:
            continue
        reason = str(row.get("reason") or "")
        if reason not in _FORCED_REASON_DETAIL:
            continue
        detail = _FORCED_REASON_DETAIL[reason]
        core_detail = row.get("detail")
        if core_detail:
            detail = f"{detail} ({core_detail})"
        return _forced_ineligible(exercise_id, reason, detail)
    if candidate.get("spinal_cost") is None:
        return _forced_ineligible(
            exercise_id,
            "spinal_cost_unknown",
            "its spinal cost is unknown, so feasibility cannot be proved",
        )
    return None


def _prune_to_forced_slot(
    document: dict[str, Any], slot_id: str
) -> dict[str, Any]:
    """Prune an exported document to the forced slot, constraints neutral.

    The amendment already fixed the rest of the session; the core is
    being asked to load-solve one chosen exercise, not to re-select a
    session. Required patterns, choose-one groups, the volume band and
    the spinal cap are session-selection constraints, so they are
    neutralised (empty/wide/zero-spent) rather than left to make a
    single forced slot infeasible for reasons that belong to the whole
    session — the amended plan's own constraint check still runs in
    the amendment path. Top-set intent is off: an amended item keeps
    the shape it was given (set-group shaping stays with the caller),
    it does not grow a top set. Modifier facts (flare reading, continuity
    anchor + calibration fact, YAML constants) are *not* neutralised: core load solving
    must see them exactly as generation does.
    """
    forced = [slot for slot in document.get("slots") or [] if slot.get("id") == slot_id]
    if len(forced) != 1:
        raise ResolverBuildError(
            "pool_generation",
            f"rust resolver input export produced no forced slot {slot_id!r}",
            details={"rust_failure": "export_failed"},
        )
    document["slots"] = forced
    document["choose_one_groups"] = []
    constraints = document.setdefault("constraints", {})
    constraints["required_patterns"] = []
    # 1_000_000 is mechanism, not a cap anyone chose: a finite stand-in
    # for "unconstrained" that no single forced slot can reach, so the
    # session-selection constraints cannot bind a load solve. The real
    # spinal/volume policy was already applied to the amended plan.
    # Spent/band are core-derived from the raw volume history
    # (schema v22), so neutralising states an unbounded cap and a
    # tolerance so wide the derived band cannot bind; the managed
    # group list and raw rows stay stated honestly.
    constraints["spinal"] = {
        "cap": 1_000_000.0,
        "set_factors": [{"max": 1000.0, "factor": 1.0}],
        "intensity_factors": [{"max": 10.0, "factor": 1.0}],
    }
    volume = constraints.setdefault("volume", {})
    volume["tolerance"] = 1_000_000.0
    top_set = constraints.setdefault("top_set", {})
    top_set["intent"] = "off"
    # Programme shaping never applies to a forced amend shape (#96, #98):
    # disable the raw DUP policy (and the forced slot's top-set/exposure
    # gate) and neutralise the session facts too, so no DUP week warning,
    # top set or under-MEV set can appear.
    forced[0]["allow_top_set"] = False
    document.setdefault("undulation", {})["enabled"] = False
    under_mev = document.setdefault("under_mev", {})
    under_mev["enabled"] = False
    under_mev.pop("groups", None)
    # No deload is derived for a forced amend shape (schema v23);
    # the caller adds the issued plan's own decision (schema v28),
    # which reduces load only. The candidate ceiling/components
    # are neutralised exactly like DUP/under-MEV.
    deload = document.setdefault("deload", {})
    deload.setdefault("schedule", {})["presentation"] = "none"
    # Per-lift components are core-derived from the history rows
    # (schema v21), so neutralising them states the lift policy
    # disabled; the rows stay for basis/load-fact derivation.
    document.setdefault("history", {}).setdefault("lift_policy", {})[
        "enabled"
    ] = False
    # The injury ceiling is core-derived from the safety policy
    # (schema v19), so neutralising it means stating a ceiling
    # policy that caps nothing; the raw rows stay, so eligibility
    # and the back-flare stage still see the real safety state.
    safety = document.setdefault("safety", {})
    load_ceiling = safety.setdefault("load_ceiling", {})
    load_ceiling["direct"] = 1.0
    load_ceiling["indirect"] = 1.0
    # Trims never apply to a forced amend shape (schema v8): the
    # amendment fixed the rest of the session, so exposure/MRV/
    # spinal trimming is neutralised like the other session facts.
    # Back-flare facts/policy and the load-stack floor are *not*
    # neutralised: the core owns the hold/dose and cap for the
    # forced pick exactly as in generation, and conversion stamps
    # the final flare state (the separated back-flare warning is
    # discarded by the caller, as the Python stage's was).
    trims = document.setdefault("trims", {})
    exposure = trims.setdefault("exposure", {})
    exposure["enabled"] = False
    for derived in ("signal", "ratio", "abstain", "groups"):
        exposure.pop(derived, None)
    mrv = trims.setdefault("mrv", {})
    mrv["enabled"] = False
    # MRV groups state the landmark policy order (schema v22);
    # they stay, disabled, with no supplied prior sets.
    for group in mrv.get("groups") or []:
        if isinstance(group, dict):
            group.pop("prior_sets", None)
    spinal = trims.setdefault("spinal", {})
    for derived in ("week", "prior_cost", "prior_mix"):
        spinal.pop(derived, None)
    # One spinal policy, two readers (schema v22): the trim cap
    # and factors state the same neutralised policy as the
    # constraint above.
    spinal["cap"] = 1_000_000.0
    spinal["set_factors"] = [{"max": 1000.0, "factor": 1.0}]
    spinal["intensity_factors"] = [{"max": 10.0, "factor": 1.0}]
    # Session fit never applies to a forced amend shape either
    # (schema v9): technique/minimum are user requests against a
    # whole session and time fit would trim the shape the
    # amendment fixed, so all three are neutralised; the YAML
    # constants stay stated honestly in the document.
    session_fit = document.setdefault("session_fit", {})
    technique = session_fit.setdefault("technique", {})
    technique["requested"] = False
    technique["include_main"] = True
    technique["patterns"] = None
    technique["pattern_note"] = None
    minimum = session_fit.setdefault("minimum", {})
    minimum["requested"] = False
    minimum["target_minutes"] = None
    minimum["include_main"] = False
    # Schema v24: a forced pick is never the explicit
    # accessory-only shape, even when amending one.
    minimum["accessories_only"] = False
    time_fit = session_fit.setdefault("time_fit", {})
    time_fit["enabled"] = False
    # The accessory-only rescue never applies to a forced pick:
    # the chosen slot resolves or refuses explicitly, it is never
    # rescued away into an accessory session (schema v15).
    session_fit["accessory_fallback_enabled"] = False
    return document


# Core deload outcome fields that describe the run, not the decision.
_DELOAD_OUTCOME_ONLY = frozenset({
    "set_reduction", "minimum_sets", "load_multiplier", "rir_add",
    "items_changed_sets", "items_changed_loads", "rir_capped",
})


def facts_item_builder(
    e1rm_policy: Mapping[str, Any],
    *,
    quality_stop_default: str,
    lead_refs: tuple[str, ...] = (),
    order_index: int | None = None,
) -> ItemBuilder:
    """Base item from the core's candidate facts: provenance and wording only.

    No load is solved here: `_apply_rust_entry` overlays the core-decided load, RIR,
    warm-ups and reduction refs for every shape, and words an unknown load from the
    core's reason. `e1rm_policy` is the exported block the core derived the basis under,
    read only to name its windows. `quality_stop_default` is the registry YAML wording
    (`config/patterns.v1.yaml`); the exported scheme normally carries it already.
    """

    def build(
        slot: Mapping[str, Any], exercise_id: str, order: int
    ) -> tuple[PrescriptionItem, tuple[str, ...]]:
        scheme = slot.get("scheme") or {}
        candidate = next(
            c
            for c in slot.get("candidates") or []
            if c.get("exercise_id") == exercise_id
        )
        # The slot is power work, or the exercise's pattern is (a core fact).
        power = bool(candidate.get("power_work"))
        bodyweight = bool(candidate.get("bodyweight"))
        quality_stop = (
            str(scheme.get("quality_stop") or quality_stop_default)
            if power
            else None
        )
        source = str(scheme.get("load_source"))
        fact = candidate.get("load_fact") or {}
        basis = (
            candidate.get("e1rm_basis")
            if source == "e1rm" and not power else None
        )
        refs, warnings = _provenance(
            exercise_id, source, fact, basis, e1rm_policy,
            bodyweight=bodyweight, quality_stop=quality_stop,
        )
        increment = candidate.get("load_increment_kg")
        if not increment:
            increment = candidate.get("rounding_increment_kg")
        item = PrescriptionItem(
            order_index=int(order if order_index is None else order_index),
            exercise_id=exercise_id,
            sets=int(scheme["sets"]),
            reps_low=int(scheme["reps_low"]),
            reps_high=int(scheme["reps_high"]),
            load_kg=None,
            load_basis="external",
            rounding_increment_kg=float(increment) if increment else 0.0,
            rir_target=None if power else scheme.get("rir_low"),
            rest_s=scheme.get("rest_seconds"),
            essential=bool(slot.get("essential")),
            reps_unit="seconds" if candidate.get("time_based") else "reps",
            rationale_refs=lead_refs + refs,
            e1rm_kg=float(basis["kg"]) if basis else None,
            e1rm_ref=str(basis["reference"]) if basis else None,
            e1rm_source_sets=basis.get("source_sets") if basis else None,
            e1rm_quality=str(basis["quality"]) if basis else None,
            e1rm_age_days=basis.get("age_days") if basis else None,
            load_factor=float(basis["decay_factor"]) if basis else 1.0,
            effort_model="quality" if power else "rir",
            quality_stop=quality_stop,
        )
        return item, warnings

    return build


def _provenance(
    exercise_id: str,
    source: str,
    fact: Mapping[str, Any],
    basis: Mapping[str, Any] | None,
    policy: Mapping[str, Any],
    *,
    bodyweight: bool,
    quality_stop: str | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Rationale refs and athlete wording for where the core's load came from."""
    if quality_stop is not None:
        # A power set is not progressed by load or scored by RIR: no rule is cited.
        return (), (f"{exercise_id}: power work — {quality_stop}",)
    evidence = str(fact.get("evidence_ref") or "")
    prior = fact.get("prior_load_kg")
    if source == "bodyweight":
        if not bodyweight:
            return (), ()
        return (), (f"{exercise_id}: bodyweight; progress by reps or sets, not load",)
    if source != "e1rm":
        if evidence:
            note = (
                (f"{exercise_id}: bodyweight, progress by reps or sets, not load",)
                if bodyweight and prior == 0 else ()
            )
            return ("PRG-DP-001", evidence), note
        if bodyweight:
            return (), (f"{exercise_id}: no history; starting at bodyweight",)
        return (), ()
    if basis is None:
        if not evidence:
            return (), ()
        return ("PRG-RIR-001", evidence), (
            f"{exercise_id}: no e1RM in the last {policy['window_days']} days; "
            "reused the last working load",
        )
    kg = float(basis["kg"])
    reference = str(basis["reference"])
    refs: tuple[str, ...] = ("PRG-RIR-001", reference)
    warnings: list[str] = []
    coverage = basis.get("source_sets")
    if coverage == 1:
        warnings.append(
            f"{exercise_id}: e1RM source has one eligible set; confidence limited"
        )
    elif coverage is not None and basis.get("selector") == "median":
        warnings.append(
            f"{exercise_id}: e1RM is the median of {coverage} sets over up to "
            f"{policy['robust_window_days']} days"
        )
    if float(basis["decay_factor"]) != 1.0:
        refs += ("MOD-E1RM-DECAY-001",)
        warnings.append(
            f"{exercise_id}: e1RM is old; decayed for the load basis "
            f"({kg:g} kg effective)"
        )
    if reference.startswith("e1rm_override:"):
        warnings.append(f"{exercise_id}: using a manual e1RM override ({kg:g} kg)")
    above = basis.get("above_typical")
    if above:
        typical = float(above["typical_kg"])
        warnings.append(
            f"{exercise_id}: the e1RM behind this load ({kg:g} kg) is "
            f"{kg / typical - 1.0:.0%} above the recent median for this lift "
            f"({typical:g} kg from {above['sets']} working sets in "
            f"{policy['plausibility']['reference_days']} days); check the source "
            "before lifting — the load is unchanged (DEC-E1RM-PLAUS-01)"
        )
    return refs, tuple(warnings)


def plan_deload_decision(plan: Mapping[str, Any]) -> dict[str, Any] | None:
    """The core deload decision an issued plan was prescribed under, if any.

    Read from the plan's stored resolver snapshot, never re-derived, so a changed item is
    solved under the same decision as the rest of the plan. A plan that states a deload but
    carries no core decision cannot be changed safely and is refused.
    """
    snapshot = plan.get("generated_session")
    rust = snapshot.get("rust") if isinstance(snapshot, Mapping) else None
    diagnostics = rust.get("diagnostics") if isinstance(rust, Mapping) else None
    outcome = diagnostics.get("deload") if isinstance(diagnostics, Mapping) else None
    if isinstance(outcome, Mapping):
        return {
            key: value for key, value in outcome.items()
            if key not in _DELOAD_OUTCOME_ONLY
        }
    notes = plan.get("notes")
    if isinstance(notes, Mapping) and notes.get("deload"):
        raise ResolverBuildError(
            "dispatch",
            "this deload plan was issued without a stored deload decision, so a changed "
            "exercise cannot be reduced to match; generate the plan again",
            details={"rust_failure": "unsupported", "unsupported": "deload_decision"},
        )
    return None


def resolve_forced_exercise(
    conn: Any,
    *,
    store: Any,
    settings: Any,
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
    entity: Mapping[str, Any],
    deload_decision: Mapping[str, Any] | None = None,
    group_shape: Sequence[Mapping[str, Any]] = (),
) -> tuple[
    PrescriptionItem,
    tuple[str, ...],
    vbt_calibration.CalibrationResult | vbt_calibration.RecentCalibration | None,
    dict[str, Mapping[str, Any]],
]:
    """Resolve one athlete-chosen substitution/addition through the core.

    Export (with the forced slot appended) → prune/neutralise →
    Rust CLI first (no adapter pre-validation; the core's typed
    exclusion is the refusal reason) → `convert` → one
    item. Every failure raises `ResolverBuildError`; there is no
    Python fallback and no extra logging. The seed follows generation
    precedence (override > stored plan seed > entropy) and the stored
    snapshot is not touched — the amendment carries it over unchanged.

    Back-flare effort hold/erector dose, the load-stack cap and
    continuity (incl. calibration, schema v14) are core-owned here, exactly as in
    generation, as is the load reduction of the plan's deload `deload_decision`;
    injury/per-lift reduction and the trims are
    neutralised for the amend shape (see `_prune_to_forced_slot`),
    so nothing applies twice and no Python reducer runs. No VBT target is
    attached here; the core calibration and its choice of targets are
    returned with the item so the caller attaches them exactly as
    generation does.
    """
    seed, _seed_source = resolve_seed(
        stored_seed_for(conn, for_date=for_date, session_type=session_type),
        settings.rust_seed_override,
    )
    forced = rust_export.ForcedSlot(
        exercise_id=exercise_id,
        order_index=int(order_index),
        sets=int(sets),
        reps_low=int(reps_low),
        reps_high=int(reps_high),
        rir_target=rir_target,
        rest_s=rest_s,
        essential=bool(essential),
        group_shape=tuple(
            {
                "sets": int(group.get("sets") or 0),
                "reps_low": int(group.get("reps_low") or 1),
                "reps_high": int(group.get("reps_high") or group.get("reps_low") or 1),
                "rir": (
                    None if group.get("rir_target") is None
                    else int(group["rir_target"])
                ),
            }
            for group in group_shape
        ),
    )
    document = export_document(
        conn,
        store=store,
        for_date=for_date,
        session_type=session_type,
        seed=seed,
        top_set_intent=None,
        forced_slot=forced,
    )
    slot = next(
        (s for s in document.get("slots") or [] if s.get("id") == forced.slot_id),
        None,
    )
    if slot is None or not slot.get("candidates"):
        raise ResolverBuildError(
            "pool_generation",
            f"rust resolver input export produced no forced slot {forced.slot_id!r}",
            details={"rust_failure": "export_failed"},
        )
    candidate = slot["candidates"][0]
    document = _prune_to_forced_slot(document, forced.slot_id)
    if deload_decision is not None:
        document["deload"]["frozen_decision"] = dict(deload_decision)
    try:
        output = run_rust_cli(
            settings.rust_cli_path, settings.rust_timeout_seconds, document
        )
    except ResolverBuildError as exc:
        # The core is the load-fact authority: its invalid-input
        # refusal for this candidate maps to the athlete-actionable
        # invalid-fact error naming the shape (issue #98 PR 2).
        detail = str((exc.details or {}).get("error_detail") or "")
        if "invalid load fact" in detail:
            raise _forced_invalid_fact(
                exercise_id,
                str((candidate.get("load_fact") or {}).get("kind") or "unknown"),
                detail,
            ) from exc
        raise
    # Quality-stop wording from the same gathered patterns document the
    # exporter read, so a YAML edit moves both together.
    from strength_coach.utils import pattern_registry

    taxonomy = getattr(store, "taxonomy", None)
    registry = pattern_registry.registry_from_config(
        getattr(getattr(store, "config", None), "patterns", None),
        entities=taxonomy.entities if taxonomy is not None else None,
    )
    try:
        converted = convert(
            document,
            output,
            item_builder=facts_item_builder(
                document["history"]["e1rm_policy"],
                quality_stop_default=registry.quality_stop_default,
                lead_refs=(FORCED_REF,),
                order_index=int(order_index),
            ),
            require_can_do=bool(settings.require_can_do),
        )
    except ResolverBuildError as exc:
        # An essential forced slot with no eligible candidate is
        # infeasible; the core's typed exclusion is the refusal
        # reason the athlete sees (issue #98 PR 2).
        if (exc.details or {}).get("rust_failure") == "infeasible":
            refusal = _forced_refusal(output, forced.slot_id, exercise_id, candidate)
            if refusal is not None:
                raise refusal from exc
        raise
    if len(converted.items) != 1 or converted.items[0].exercise_id != exercise_id:
        # An accessory forced slot the core omitted: its typed
        # exclusion (or unknown spinal cost) is the refusal, never
        # a silently dropped substitution.
        refusal = _forced_refusal(output, forced.slot_id, exercise_id, candidate)
        if refusal is not None:
            raise refusal
        raise ResolverBuildError(
            "assignment_search",
            f"rust resolver did not resolve the forced substitution "
            f"{exercise_id} (slot {forced.slot_id} omitted)",
            details={
                "rust_failure": "forced_omitted",
                "exercise_id": exercise_id,
                "omitted_slots": list(converted.omitted_slots),
            },
        )
    item = converted.items[0]
    detail = converted.assignment_details[0] if converted.assignment_details else {}
    refs = item.rationale_refs
    if (
        item.load_kg not in (None, 0.0)
        and (detail.get("load_fact") or {}).get("kind") in ("e1rm", "latest_load")
        and "PRG-RIR-001" not in refs
    ):
        refs = refs + ("PRG-RIR-001",)
    updates: dict[str, Any] = {"rationale_refs": refs}
    if item.load_kg is None and item.unknown_load_reason is None:
        reason = detail.get("load_unknown_reason") or "needs_load_basis"
        updates["unknown_load_reason"] = (
            f"{exercise_id}: load unknown ({reason}); not invented"
        )
    elif item.load_kg is None and detail.get("load_unknown_reason"):
        # Name the core's typed reason explicitly instead of only
        # the builder's generic text.
        reason = str(detail["load_unknown_reason"])
        if reason not in str(item.unknown_load_reason):
            updates["unknown_load_reason"] = (
                f"{item.unknown_load_reason} [{reason}]"
            )
    if updates:
        item = replace(item, **updates)
    warnings = converted.warnings
    if group_shape and not item.set_groups and item.load_kg is not None:
        warnings += ("set-group shape was dropped because the replacement set count changed",)
    return item, warnings, vbt_result_from_output(output), converted.velocity

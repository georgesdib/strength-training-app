"""Independent validity checker for Rust resolver output (issue #80, P3).

Validates one Rust output document against its input document only: pool
containment, hard eligibility, dwell cap, choose-one exactly-one (with the
documented empty-pool skip rules), scaled spinal cap, required-pattern
coverage by distinct slots, scheme fidelity, load consistency (modifier
arithmetic, Epley at reps-low, rounding down to the increment), top-set
structure, warm-up ramp, volume ledger, time estimate, DUP final
scheme, under-MEV obligation, the injury-ceiling/per-lift/deload
load reduction and the back-flare hold/dose, automatic load-stack
cap, exposure/MRV/spinal trims, technique throttle/minimum
session/time fit (issue #96), continuity calibration
(schema v14) and, schema v15 (issue #105), typed load facts
(every shape validated and its base load recomputed from the
stated evidence, modifiers applied in the core) and the
accessory-only rescue (trigger, essential omission, fill/cap
sets within time/volume/spinal/per-slot caps, outcome and
warning re-derived). Selection-time facts (required
coverage, spinal selection total, stable order, programme
outcomes) are judged on the pre-trim assignment reconstructed from
the spinal/minimum/time-fit `removed_slots`; ledger/time/loads/
top-set are judged on the final fitted assignment prescribed. Schema v18
(issue #98 PR 1) is re-derived independently from the raw input first:
hinge day, block week, DUP plan/scheme, competition window/top-set RIR,
top-set eligibility, exposure inputs and continuity anchor. Schema v19
(issue #98 PR 2) safety facts are likewise re-derived from the raw
`safety` rows/policy: known-as-of injury/modifier-flare state, dated
back-flare state/treatment, suitability, constraint veto, injury
exclusion/regions and the per-lift ceiling. Schema v21 (issue #98
PR 3) history facts are likewise re-derived from the raw `history`
rows/policy: dwell/last-used, e1RM basis/decay, load
facts/progression evidence, per-lift components (including the VBT
calibration median) and the continuity calibration fit; supplied
derived fields are never trusted because they are not on the wire.
Schema v22 (issue #98 PR 4) volume/exposure/spinal history is
likewise re-derived from ``history.continuity_sets`` plus the raw
``volume`` rows/policy: the weekly ledger constraint, under-MEV
judgements with injury-blocked regions, the exposure signal/
groups/abstentions, MRV prior sets and the spinal week/prior
cost/mix/spent. Schema v23 (issue #98 PR 5) deload trigger/scope
is likewise re-derived from the raw schedule/ledger rows, symptom
rows and resolved policy: the due scheduled occurrence, acceptance
overlay, deferral presentability, spinal/local reactive triggers,
presentation composition and the structured evaluation; the core
returns no deload copy, so any deload warning in the output is a
violation. Schema v24 adds the explicit accessory-only minimum
shape: the typed `accessories_only` request (positive shaped
target, no essential/main slot, no required patterns) is checked
as an input invariant, emptied shaped slots omit, an all-emptied
shape is typed infeasibility, and the minimum outcome/warning
are re-derived for that shape (no warning when the shape already
fits). Minimum trimming is exercise by exercise in reverse
order — sets concentrated on one exercise to zero/gone, then the
next — never round-robin thinning.

Offline home of the checker: `tools/rust_validity.py` re-exports it for
the corpus harness and targeted development checks. It is deliberately
not on the production request path: the Rust core is the decision
authority and its typed output is converted without a second
derivation. The checker deliberately imports nothing else from ``strength_coach``
and no resolver core logic: the rules below are restated from ``rust/README.md``
(principles, P2 load design, output reference) so a bug shared by the Rust
core and this checker would have to be written twice, in two languages,
from the same document. It is the checker the P3 corpus harness
(``tools/rust_corpus.py``) runs on every Rust result.

A typed ``infeasible`` output is *valid* here when it is well-formed: this
checker does not re-run search to prove infeasibility (that would be the
resolver again). The corpus harness classifies infeasibility separately,
against the Python result. An ``error`` output is always a violation: the
exporter produced a document the core rejected.
"""

from __future__ import annotations

import copy
import datetime as dt
import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# Mechanism, not policy: the wire-format version this checker is
# written for. An unknown version is a violation, never guessed.
SUPPORTED_SCHEMA_VERSION = 34
# Float-comparison tolerance for re-derived arithmetic. Mechanism:
# it absorbs representation error only; it is far below any policy
# quantity (a set, a kilogram increment, a spinal-cost unit).
EPS = 1e-6
# Precision when the equipment increment is unknown (10 g),
# restated from the README: mechanism, not policy, and the same
# value the core names UNKNOWN_INCREMENT_KG.
UNKNOWN_INCREMENT_KG = 0.01
# The largest injury/per-lift RIR bump a top set absorbs is
# DEC-RESOLVER-14 policy supplied in the input document
# (constraints.top_set.max_absorbed_rir_bump, from YAML); the
# checker reads it from the document, never a compiled copy.
# Top of the working effort scale (DEC-RIR-01/05, restated from
# the README): schema v11 types absolute RIR targets/floors/caps
# as working RIR 0..=5 and states a warm-up as "warm_up". A
# numeric value above this in either document is malformed, and
# every re-derived raise saturates here instead of crossing
# onto the stored warm-up sentinel.
MAX_WORKING_RIR = 5


def _is_working_rir(value: Any) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 0 <= value <= MAX_WORKING_RIR
    )


def _saturating_rir_add(rir: int, delta: int) -> int:
    """Raise a working target by a delta, capped at the scale top."""
    return min(MAX_WORKING_RIR, int(rir) + int(delta))

# Infeasibility vocabulary of the output document. Mechanism: these
# names are the contract with the Rust core, not tunable policy.
INFEASIBLE_CONSTRAINTS = {
    "no_eligible_candidate",
    "choose_one_unsatisfiable",
    "required_pattern_uncovered",
    "spinal_cap",
    "search_budget_exhausted",
    "volume_band",
    "time_target",
    "top_set_intent",
}


@dataclass(frozen=True)
class Violation:
    """One validity failure: stable code, human message, slot if local."""

    code: str
    message: str
    slot_id: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "slot_id": self.slot_id}


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _flare_severity(modifiers: dict[str, Any]) -> str | None:
    """Judged severity from the typed flare reading (schema v10).

    The level is provenance; this checker matches on severity
    exactly as the core does and never re-derives the mild/full
    boundary from the level.
    """
    reading = modifiers.get("flare")
    if not isinstance(reading, dict):
        return None
    severity = reading.get("severity")
    return severity if isinstance(severity, str) else None


def _dose_load_kg(dose: Any) -> float | None:
    """Load a typed dose ceiling prescribes, or None if no dose.

    Bodyweight is its own kind (schema v10), never a 0.0 float
    sentinel; an added-kg ceiling carries its kg.
    """
    if not isinstance(dose, dict):
        return None
    if dose.get("kind") == "bodyweight":
        return 0.0
    if dose.get("kind") == "added_kg":
        return _num(dose.get("kg"))
    return None


def _dose_matches(got: Any, want: Any) -> bool:
    """Typed dose-ceiling equality (kind exact, kg within EPS)."""
    if want is None or got is None:
        return want is None and got is None
    if not isinstance(got, dict) or got.get("kind") != want.get("kind"):
        return False
    if want.get("kind") == "bodyweight":
        return True
    return _close(got.get("kg"), float(want.get("kg") or 0.0), tol=1e-9)


def _close(a: Any, b: float, tol: float = 1e-6) -> bool:
    value = _num(a)
    return value is not None and math.isfinite(value) and abs(value - b) <= tol


def _round_down(value: float, increment: float) -> float:
    if increment <= 0 or not math.isfinite(value):
        return value
    return math.floor((value + 1e-9) / increment) * increment


def _epley_load(e1rm_kg: float, reps: int, rir: int) -> float:
    # Epley inversion. The /30 is the methodology's defining constant
    # (the same identity the Python load solver and the Rust core
    # use), restated here so the checker stays independent; it is
    # not a tunable threshold and does not belong in YAML.
    return e1rm_kg / (1.0 + (reps + rir) / 30.0)


def _parse_iso_date(value: Any) -> dt.date | None:
    if value is None:
        return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _prepared_block_week(calendar: Mapping[str, Any], session_date: Any) -> int | None:
    start = _parse_iso_date(calendar.get("block_start_date"))
    when = _parse_iso_date(session_date)
    if start is None or when is None or when < start:
        return None
    weeks: set[tuple[int, int]] = set()
    for key in ("session_dates", "measured_override_dates"):
        values = calendar.get(key) or []
        if not isinstance(values, list):
            raise ValueError(f"calendar.{key} must be a list")
        for value in values:
            day = _parse_iso_date(value)
            if day is not None and start <= day <= when:
                iso = day.isocalendar()
                weeks.add((iso[0], iso[1]))
    frozen: set[tuple[int, int]] = set()
    intervals = calendar.get("break_intervals") or []
    if not isinstance(intervals, list):
        raise ValueError("calendar.break_intervals must be a list")
    for interval in intervals:
        if not isinstance(interval, Mapping):
            raise ValueError("calendar.break_intervals entries must be objects")
        day = _parse_iso_date(interval.get("starts_on"))
        stop = _parse_iso_date(interval.get("ends_on"))
        if day is None or stop is None or stop < start or day > when:
            continue
        day = max(day, start)
        stop = min(stop, when)
        while day <= stop:
            iso = day.isocalendar()
            frozen.add((iso[0], iso[1]))
            day += dt.timedelta(days=1)
    weeks -= frozen
    week = max(1, len(weeks))
    last = _parse_iso_date(calendar.get("last_session_date"))
    long_gap = calendar.get("long_gap_days")
    if not isinstance(long_gap, int) or isinstance(long_gap, bool):
        raise ValueError("calendar.long_gap_days must be an integer")
    if last is not None and (when - last).days >= long_gap:
        week = max(1, week - 1)
    return week


def _prepared_competition_window(
    calendar: Mapping[str, Any], session: Mapping[str, Any], settings: Mapping[str, Any]
) -> str:
    competition = settings.get("competition")
    if not isinstance(competition, Mapping):
        raise ValueError("settings.competition must be supplied")
    if not competition.get("override_enabled"):
        return "none"
    competition_day = _parse_iso_date(calendar.get("competition_date"))
    day = _parse_iso_date(session.get("date"))
    if competition_day is None or day is None:
        return "none"
    days = (competition_day - day).days
    if days < 0:
        return "none"
    if days <= int(competition["taper_days"]):
        return "taper"
    if days <= int(competition["peak_weeks"]) * 7:
        return "peak"
    return "none"


def _prepared_top_rir(
    scheme: str | None, window: str, constraint: Mapping[str, Any]
) -> int | None:
    if window == "taper":
        return None
    if window == "peak":
        return 1
    rir_by_scheme = constraint.get("rir_by_scheme") or {}
    if not isinstance(rir_by_scheme, Mapping):
        raise ValueError("constraints.top_set.rir_by_scheme must be an object")
    raw = rir_by_scheme.get(scheme) if scheme is not None else None
    if raw is None:
        raw = constraint.get("default_rir")
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError("top-set RIR policy must be integer working RIRs")
    value = max(1, raw)
    if value > int(constraint["fallback_above_rir"]):
        return None
    return value


def _prepared_scheme_applicable(
    undulation: Mapping[str, Any],
    name: str,
    scheme: Mapping[str, Any],
    exercise_id: str,
    essential: bool,
) -> bool:
    override_allowed = (
        name == undulation.get("maximal_hinge_scheme")
        and bool(undulation.get("maximal_hinge_allowed"))
        and exercise_id in (undulation.get("maximal_hinge_exercise_ids") or [])
    )
    if exercise_id in (scheme.get("exclude") or []) and not override_allowed:
        return False
    return not (name in (undulation.get("main_only_schemes") or []) and not essential)


def _prepared_dup_slot(
    slot: Mapping[str, Any],
    plan: list[Mapping[str, Any]],
    window: str,
    constraint: Mapping[str, Any],
    undulation: Mapping[str, Any],
) -> dict[str, Any] | None:
    scheme_slot = slot.get("scheme") or {}
    if scheme_slot.get("power") or not plan:
        return None
    essential = bool(slot.get("essential"))
    layer = "main" if essential else "accessory"
    entry = next((row for row in plan if row.get("layer") == layer), None)
    if entry is None:
        return None
    schemes = undulation.get("schemes") or {}
    if not isinstance(schemes, Mapping):
        raise ValueError("undulation.schemes must be an object")
    fallback_name = (
        undulation.get("fallback_main") if essential else undulation.get("fallback_accessory")
    )
    name = str(entry.get("scheme_name"))
    if name in (undulation.get("main_only_schemes") or []) and not essential:
        name = str(fallback_name)
    if name not in schemes or str(fallback_name) not in schemes:
        raise ValueError(f"undulation plan/fallback names an unknown scheme for slot {slot.get('id')!r}")
    scheme = schemes[name]
    fallback = schemes[str(fallback_name)]
    override_ids = (
        sorted(str(item) for item in (undulation.get("maximal_hinge_exercise_ids") or []))
        if name == undulation.get("maximal_hinge_scheme")
        and undulation.get("maximal_hinge_allowed")
        else []
    )
    warning_ids: list[str] = []
    if name == undulation.get("maximal_hinge_scheme") and essential:
        for candidate in slot.get("candidates") or []:
            exercise_id = str(candidate.get("exercise_id"))
            pattern = candidate.get("pattern")
            if (
                pattern in (undulation.get("hinge_warning_patterns") or [])
                and _prepared_scheme_applicable(
                    undulation, name, scheme, exercise_id, essential
                )
            ):
                warning_ids.append(exercise_id)
    return {
        "layer": layer,
        "scheme_name": name,
        "reps_low": int(scheme["reps_low"]),
        "reps_high": int(scheme["reps_high"]),
        "fallback_name": str(fallback_name),
        "fallback_reps_low": int(fallback["reps_low"]),
        "fallback_reps_high": int(fallback["reps_high"]),
        "excluded_exercise_ids": [str(item) for item in (scheme.get("exclude") or [])],
        "override_exercise_ids": override_ids,
        "warning_exercise_ids": warning_ids,
        "top_rir": _prepared_top_rir(name, window, constraint),
        "fallback_top_rir": _prepared_top_rir(str(fallback_name), window, constraint),
    }


def _prepared_candidate_facts(
    slot: Mapping[str, Any],
    candidate: dict[str, Any],
    dup: Mapping[str, Any] | None,
    session_date: Any,
) -> None:
    scheme = slot.get("scheme") or {}
    is_main = slot.get("role") == "main" and bool(slot.get("allow_top_set"))
    basis = candidate.get("e1rm_basis")
    exposure = None
    if is_main and isinstance(basis, Mapping):
        rir_low = scheme.get("rir_low")
        reps_low = int(scheme["reps_low"])
        if dup is not None and not scheme.get("power"):
            exercise_id = str(candidate.get("exercise_id"))
            excluded = exercise_id in (dup.get("excluded_exercise_ids") or []) and (
                exercise_id not in (dup.get("override_exercise_ids") or [])
            )
            reps_low = int(dup["fallback_reps_low" if excluded else "reps_low"])
        intensity = (
            1.0 / (1.0 + (reps_low + int(rir_low)) / 30.0)
            if rir_low is not None
            else None
        )
        exposure = {
            "intensity": intensity,
            "e1rm_quality": basis.get("quality"),
            "e1rm_age_days": basis.get("age_days"),
        }
    eligible_lift = bool(candidate.get("primary_compound"))
    essential = bool(slot.get("essential"))
    rir_low_present = scheme.get("rir_low") is not None
    sets = int(scheme["sets"])
    applies = bool(
        is_main
        and eligible_lift
        and essential
        and rir_low_present
        and sets >= 2
        and isinstance(basis, Mapping)
        and candidate.get("loadable")
    )
    if applies and (candidate.get("load_fact") or {}).get("kind") != "e1rm":
        applies = False
    last = _parse_iso_date(candidate.get("last_choice_date"))
    when = _parse_iso_date(session_date)
    continuity = None
    if last is not None and when is not None:
        continuity = {
            "gap_days": max((when - last).days, 0),
            "anchor_load_kg": None,
            "anchor_e1rm_kg": (
                float(basis["kg"]) if isinstance(basis, Mapping) else None
            ),
        }
    candidate["exposure"] = exposure
    candidate["top_set_would_apply"] = applies if is_main else None
    candidate["top_set_lift_ineligible"] = bool(
        is_main and not eligible_lift and essential and rir_low_present
    )
    candidate["continuity"] = continuity



# --- Training-history derivation (schema v21, issue #98 PR 3;
# dwell counts are adapter-supplied at schema v22) ---
#
# Independent restatement of the README history contract: last-used,
# e1RM basis/decay, load evidence/fact, per-lift
# components with the VBT calibration median, and the continuity
# calibration fit, all from the raw bounded rows and supplied
# policy in the `history` block. The e1RM rep caps arrive in
# `history.e1rm_policy` (thresholds YAML, profile-resolved) and
# are read from the document, never compiled in; the MAD scale
# and the SplitMix64 bootstrap generator are methodology
# definitions restated from the README, not policy.
#
# The reps-typo flag name, restated from the README: this checker
# imports nothing from the package (see module docstring), so the
# name is defined once here rather than imported from its single
# host definition in `ingest.clean` (`FLAG_REPS_TYPO`). A rename
# must move both, the core's `SetFlag::RepsTypo` and the README.
FLAG_REPS_TYPO = "REPS_TYPO"
_MAD_TO_SIGMA = 1.4826


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def _mad(values: list[float]) -> float | None:
    centre = _median(values)
    if centre is None:
        return None
    raw = _median([abs(value - centre) for value in values])
    return None if raw is None else raw * _MAD_TO_SIGMA


def _round4(value: float) -> float:
    return round(value * 10000.0) / 10000.0


def _effort_rir(value: Any) -> int | None:
    number = _num(value)
    if number is None or not math.isfinite(number):
        return None
    rounded = round(number)
    return rounded if 0 <= rounded <= MAX_WORKING_RIR else None


def _rir_within(value: Any, low: int, high: int) -> bool:
    effort = _effort_rir(value)
    return effort is not None and low <= effort <= high


def _set_e1rm(
    row: Mapping[str, Any],
    applicable: bool,
    max_reliable_reps: float,
    max_usable_reps: float,
) -> tuple[float, str] | None:
    if not applicable:
        return None
    load = _num(row.get("load_kg"))
    reps = _num(row.get("reps"))
    if (
        load is None
        or reps is None
        or not math.isfinite(load)
        or load <= 0
        or not math.isfinite(reps)
        or reps <= 0
        or reps > max_usable_reps
    ):
        return None
    raw_rir = _num(row.get("rir"))
    rir = (
        raw_rir
        if raw_rir is not None
        and _effort_rir(raw_rir) is not None
        and 0.0 <= raw_rir <= MAX_WORKING_RIR
        else 0.0
    )
    kg = load * (1.0 + (reps + rir) / 30.0)
    return kg, "ok" if reps <= max_reliable_reps else "degraded"


def _prepare_history(prepared: dict[str, Any]) -> None:
    """Re-derive the v21 history facts from the raw rows/policy.

    Malformed history policy or rows raise, exactly as a document
    the core would reject.
    """
    history = prepared.get("history")
    if not isinstance(history, Mapping):
        raise ValueError("input history must be an object")
    session = prepared.get("session") or {}
    session_date = _parse_iso_date(session.get("date"))
    if session_date is None:
        raise ValueError("session.date is not an ISO date")
    session_text = str(session.get("date"))[:10]
    settings = prepared.get("settings") or {}
    modifiers = settings.get("modifiers") or {}
    load_adjustment_settings = settings.get("load_adjustment") or {}

    def policy(name: str) -> Mapping[str, Any]:
        value = history.get(name)
        if not isinstance(value, Mapping):
            raise ValueError(f"history.{name} must be an object")
        return value

    e1rm_policy = policy("e1rm_policy")
    if e1rm_policy.get("source") not in ("best_usable", "median", "most_recent"):
        raise ValueError(
            "history.e1rm_policy.source must name a set selector, not override"
        )
    window_days = e1rm_policy.get("window_days")
    robust_days = e1rm_policy.get("robust_window_days")
    if (
        not isinstance(window_days, int)
        or isinstance(window_days, bool)
        or not isinstance(robust_days, int)
        or isinstance(robust_days, bool)
        or window_days == 0
        or robust_days > window_days
    ):
        raise ValueError(
            "history.e1rm_policy windows must be positive with robust within window"
        )
    max_reliable_reps = e1rm_policy.get("max_reliable_reps")
    max_usable_reps = e1rm_policy.get("max_usable_reps")
    if (
        not isinstance(max_reliable_reps, int)
        or isinstance(max_reliable_reps, bool)
        or not isinstance(max_usable_reps, int)
        or isinstance(max_usable_reps, bool)
        or max_reliable_reps <= 0
        or max_reliable_reps > max_usable_reps
    ):
        raise ValueError(
            "history.e1rm_policy rep caps must be positive with "
            "reliable within usable"
        )
    decay_policy = e1rm_policy.get("decay")
    if not isinstance(decay_policy, Mapping):
        raise ValueError("history.e1rm_policy.decay must be an object")
    grace = _num(decay_policy.get("grace_days"))
    weekly = _num(decay_policy.get("weekly_decay"))
    max_decay = _num(decay_policy.get("max_decay"))
    if (
        grace is None
        or not math.isfinite(grace)
        or grace < 0
        or weekly is None
        or not math.isfinite(weekly)
        or weekly < 0
        or max_decay is None
        or not math.isfinite(max_decay)
        or not 0.0 <= max_decay <= 1.0
    ):
        raise ValueError("history.e1rm_policy.decay is out of range")
    progression = policy("progression_policy")
    if not progression.get("window_sessions"):
        raise ValueError(
            "history.progression_policy.window_sessions must be positive"
        )
    vbt_policy = policy("vbt_policy")

    def vbt_int(name: str) -> int:
        value = vbt_policy.get(name)
        return value if isinstance(value, int) and not isinstance(value, bool) else -1

    outlier_k = _num(vbt_policy.get("outlier_k"))
    min_span = _num(vbt_policy.get("min_load_span"))
    min_fraction = _num(vbt_policy.get("min_load_fraction"))
    if (
        vbt_int("reps_min") == 0
        or vbt_int("reps_min") > vbt_int("reps_max")
        or vbt_int("fit_rir_low") > vbt_int("fit_rir_high")
        or vbt_int("fit_rir_high") > MAX_WORKING_RIR
        or vbt_int("min_sets_lift") == 0
        or vbt_int("min_sessions_lift") == 0
        or vbt_int("min_sets_family") == 0
        or vbt_int("min_distinct_loads") == 0
        or vbt_int("outlier_min_group") == 0
        or vbt_int("pooled_min_sets_per_rep") == 0
        or vbt_int("min_distinct_reps") == 0
        or outlier_k is None
        or not math.isfinite(outlier_k)
        or outlier_k <= 0
        or min_span is None
        or not math.isfinite(min_span)
        or not 0.0 <= min_span <= 1.0
        or min_fraction is None
        or not math.isfinite(min_fraction)
        or not 0.0 <= min_fraction <= 1.0
    ):
        raise ValueError("history.vbt_policy is out of range")
    continuity_policy = policy("continuity_policy")
    confidence = _num(continuity_policy.get("confidence"))
    max_ci = _num(continuity_policy.get("max_ci_width"))
    floor = _num(continuity_policy.get("factor_floor"))
    min_ratio = _num(continuity_policy.get("min_ratio"))
    max_ratio = _num(continuity_policy.get("max_ratio"))
    if (
        confidence is None
        or not math.isfinite(confidence)
        or not 0.0 < confidence < 1.0
        or max_ci is None
        or not math.isfinite(max_ci)
        or max_ci < 0
        or floor is None
        or not math.isfinite(floor)
        or not 0.0 <= floor <= 1.0
        or min_ratio is None
        or not math.isfinite(min_ratio)
        or max_ratio is None
        or not math.isfinite(max_ratio)
        or min_ratio > max_ratio
    ):
        raise ValueError("history.continuity_policy is out of range")
    for name in ("lift_e1rm_tolerance", "lift_velocity_tolerance"):
        value = _num(load_adjustment_settings.get(name))
        if value is None or not math.isfinite(value) or value <= 0:
            raise ValueError(
                "settings.load_adjustment lift component policy is out of range"
            )
    if _num(load_adjustment_settings.get("lift_rir_reference")) is None:
        raise ValueError(
            "settings.load_adjustment lift component policy is out of range"
        )

    dwell_counts = history.get("dwell_counts")
    if not isinstance(dwell_counts, Mapping):
        raise ValueError("history.dwell_counts must be an object")
    for exercise_id, count in dwell_counts.items():
        if (
            isinstance(count, bool)
            or not isinstance(count, int)
            or count < 0
        ):
            raise ValueError(
                f"history.dwell_counts[{exercise_id}] must be a non-negative integer"
            )

    candidate_days = history.get("candidate_days") or {}
    if not isinstance(candidate_days, Mapping):
        raise ValueError("history.candidate_days must be an object")
    for exercise_id, days in candidate_days.items():
        for day in days or []:
            if _parse_iso_date(day) is None:
                raise ValueError(
                    f"history candidate_days[{exercise_id}] date {day!r} "
                    "is not an ISO date"
                )

    def rows(name: str) -> list[Mapping[str, Any]]:
        values = history.get(name) or []
        if not isinstance(values, list):
            raise ValueError(f"history.{name} must be a list")
        seen: set[Any] = set()
        for row in values:
            if not isinstance(row, Mapping):
                raise ValueError(f"history.{name} entries must be objects")
            if row.get("set_id") in seen:
                raise ValueError(
                    f"history.{name} repeats set_id {row.get('set_id')}"
                )
            seen.add(row.get("set_id"))
            if _parse_iso_date(row.get("date")) is None:
                raise ValueError(f"history {name} date is not an ISO date")
            for field in ("load_kg", "reps", "rir", "velocity_mps"):
                value = row.get(field)
                if value is not None and (
                    _num(value) is None or not math.isfinite(float(value))
                ):
                    raise ValueError(
                        f"history.{name} set {row.get('set_id')} {field} "
                        "is not finite"
                    )
        return values

    e1rm_sets = rows("e1rm_sets")
    load_sets = rows("load_sets")
    lift_sets = rows("lift_sets")
    vbt_sets = rows("vbt_sets")
    continuity_sets = rows("continuity_sets")
    overrides = history.get("overrides") or []
    for row in overrides:
        if _parse_iso_date(row.get("effective_from")) is None or (
            row.get("expires_on") is not None
            and _parse_iso_date(row.get("expires_on")) is None
        ):
            raise ValueError("history overrides date is not an ISO date")
        kg = _num(row.get("e1rm_kg"))
        if kg is None or not math.isfinite(kg) or kg <= 0:
            raise ValueError(
                f"history override {row.get('override_id')} e1rm_kg "
                "must be finite and positive"
            )
    withdrawals = history.get("withdrawals") or []
    for row in withdrawals:
        if _parse_iso_date(row.get("effective_from")) is None:
            raise ValueError("history withdrawals date is not an ISO date")

    equivalents = history.get("equivalents") or {}
    applicable_map = history.get("e1rm_applicable") or {}

    def applicable(exercise_id: str) -> bool:
        return bool(applicable_map.get(exercise_id, False))

    def in_group(candidate: str, exercise_id: str) -> bool:
        return exercise_id == candidate or exercise_id in (
            equivalents.get(candidate) or []
        )

    calendar = prepared.get("calendar") or {}
    last_session = _parse_iso_date(calendar.get("last_session_date"))

    def decay_factor(age_days: float) -> float:
        # A gap reaching the continuity medium band suspends
        # decay: continuity owns that absence.
        medium_gap = modifiers.get("continuity_medium_gap_days")
        if (
            last_session is not None
            and isinstance(medium_gap, int)
            and (session_date - last_session).days >= medium_gap
        ):
            return 1.0
        if not decay_policy.get("apply") or age_days <= float(grace or 0.0):
            return 1.0
        weeks = (age_days - float(grace or 0.0)) / 7.0
        return max(
            1.0 - float(weekly or 0.0) * weeks, 1.0 - float(max_decay or 0.0)
        )

    def derive_basis(exercise_id: str) -> tuple[dict[str, Any] | None, float]:
        in_force = [
            row
            for row in overrides
            if row.get("exercise_id") == exercise_id
            and str(row.get("effective_from"))[:10] <= session_text
            and (
                row.get("expires_on") is None
                or str(row.get("expires_on"))[:10] >= session_text
            )
        ]
        if in_force:
            row = max(
                in_force,
                key=lambda item: (
                    str(item.get("effective_from")),
                    int(item.get("override_id") or 0),
                ),
            )
            past = [
                item
                for item in withdrawals
                if item.get("exercise_id") == exercise_id
                and str(item.get("effective_from"))[:10] <= session_text
            ]
            withdrawn = False
            if past:
                latest = max(
                    past,
                    key=lambda item: (
                        str(item.get("effective_from")),
                        int(item.get("withdrawal_id") or 0),
                    ),
                )
                withdrawn = (
                    str(latest.get("effective_from")),
                    str(latest.get("created_at")),
                ) >= (
                    str(row.get("effective_from")),
                    str(row.get("created_at")),
                )
            if not withdrawn:
                effective = _parse_iso_date(row.get("effective_from"))
                age = (session_date - effective).days if effective else 0
                decay = decay_factor(float(age))
                return (
                    {
                        "kg": float(row["e1rm_kg"]) * decay,
                        "quality": "ok",
                        "age_days": age,
                        "selector": "override",
                    },
                    decay if decay != 1.0 else 1.0,
                )
        cutoff = session_date - dt.timedelta(days=int(window_days))
        usable: list[dict[str, Any]] = []
        for row in e1rm_sets:
            if not row.get("is_working_set") or not in_group(
                exercise_id, str(row.get("exercise_id"))
            ):
                continue
            day = _parse_iso_date(row.get("date"))
            if day is None or day < cutoff or day > session_date:
                continue
            estimate = _set_e1rm(
            row,
            applicable(str(row.get("exercise_id"))),
            float(max_reliable_reps),
            float(max_usable_reps),
        )
            if estimate is None:
                continue
            e1rm, quality = estimate
            decay = decay_factor(float((session_date - day).days))
            usable.append(
                {
                    "row": row,
                    "date": day,
                    "e1rm": e1rm,
                    "quality": quality,
                    "decay": decay,
                    "effective": e1rm * decay,
                }
            )
        if not usable:
            return None, 1.0
        source = str(e1rm_policy.get("source"))
        if source == "median":
            robust_start = session_date - dt.timedelta(days=int(robust_days))
            pool = [item for item in usable if item["date"] >= robust_start]
            if not pool:
                pool = usable
            raw = _median([item["e1rm"] for item in pool]) or 0.0
            effective = _median([item["effective"] for item in pool]) or 0.0
            decay = effective / raw if raw > 0 else 1.0
            quality = (
                "degraded"
                if any(item["quality"] == "degraded" for item in pool)
                else "ok"
            )
            latest = max(
                pool, key=lambda item: (item["date"], int(item["row"]["set_id"]))
            )
            age = (session_date - latest["date"]).days
            decayed = decay < 1.0 - 1e-9
            kg = effective
        elif source == "most_recent":
            item = max(
                usable,
                key=lambda entry: (entry["date"], int(entry["row"]["set_id"])),
            )
            kg, quality, decay = item["effective"], item["quality"], item["decay"]
            age = (session_date - item["date"]).days
            decayed = decay != 1.0
        else:
            item = max(
                usable,
                key=lambda entry: (
                    entry["effective"],
                    entry["date"],
                    int(entry["row"]["set_id"]),
                ),
            )
            kg, quality, decay = item["effective"], item["quality"], item["decay"]
            age = (session_date - item["date"]).days
            decayed = decay != 1.0
        return (
            {"kg": kg, "quality": quality, "age_days": age, "selector": source},
            decay if decayed else 1.0,
        )

    def derive_evidence(exercise_id: str) -> dict[str, Any]:
        group = sorted(
            (
                row
                for row in load_sets
                if in_group(exercise_id, str(row.get("exercise_id")))
                and (_parse_iso_date(row.get("date")) or session_date)
                <= session_date
            ),
            key=lambda row: (str(row.get("date")), int(row["set_id"])),
        )
        loaded = [
            row
            for row in group
            if row.get("is_working_set") and row.get("load_kg") is not None
        ]
        latest = (
            max(loaded, key=lambda row: (str(row.get("date")), int(row["set_id"])))
            if loaded
            else None
        )
        decision = "hold_load"
        rep_top = (progression.get("rep_range_top_by_exercise") or {}).get(
            exercise_id
        )
        if (
            exercise_id in (progression.get("scoped_exercise_ids") or [])
            and rep_top is not None
            and group
        ):
            order = list(dict.fromkeys(str(row.get("session_id")) for row in group))
            recent = set(order[-int(progression["window_sessions"]) :])
            comparable = [
                row
                for row in group
                if str(row.get("session_id")) in recent
                and row.get("is_working_set")
                and row.get("reps") is not None
                and row.get("rir") is not None
                and FLAG_REPS_TYPO not in (row.get("flags") or [])
            ]
            if comparable and all(
                float(row["reps"]) >= float(rep_top)
                and float(row["rir"]) >= float(progression["min_rir_at_top"])
                for row in comparable
            ):
                decision = "add_increment"
        return {
            "prior_load_kg": (
                None if latest is None else float(latest["load_kg"])
            ),
            "evidence_ref": (
                None
                if latest is None
                else f"set:{latest.get('date')}/{latest.get('set_id')}"
            ),
            "decision": decision,
        }

    def derive_load_fact(
        slot: Mapping[str, Any],
        candidate: Mapping[str, Any],
        evidence: Mapping[str, Any],
    ) -> dict[str, Any]:
        scheme = slot.get("scheme") or {}
        prior = evidence.get("prior_load_kg")
        increment = _num(candidate.get("load_increment_kg"))
        if increment is None or increment <= 0:
            increment = _num(candidate.get("rounding_increment_kg"))
        if increment is None or increment <= 0:
            increment = UNKNOWN_INCREMENT_KG

        def fact(
            kind: str,
            base: float | None,
            *,
            decision: str | None = None,
            unknown_reason: str | None = None,
            with_prior: bool = True,
        ) -> dict[str, Any]:
            return {
                "kind": kind,
                "base_load_kg": base,
                "prior_load_kg": prior if with_prior else None,
                "decision": decision,
                "evidence_ref": (
                    evidence.get("evidence_ref")
                    if with_prior and prior is not None
                    else None
                ),
                "unknown_reason": unknown_reason,
            }

        bodyweight = bool(candidate.get("bodyweight"))
        loadable = bool(candidate.get("loadable"))
        if scheme.get("power"):
            if bodyweight:
                return fact("power_quality", 0.0)
            return fact(
                "power_quality",
                None,
                unknown_reason="power_quality_stop_no_load_target",
            )
        if candidate.get("time_based"):
            if bodyweight:
                return fact("time_based", 0.0)
            if prior is not None:
                return fact("time_based", _round_down(float(prior), increment))
            return fact("time_based", None, unknown_reason="no_working_history")
        source = str(scheme.get("load_source"))
        if source == "bodyweight":
            if bodyweight:
                return fact("bodyweight", 0.0)
            return fact(
                "unknown",
                None,
                unknown_reason="bodyweight_source_mismatch",
                with_prior=False,
            )
        if source == "e1rm":
            if loadable and candidate.get("e1rm_basis") is not None:
                return fact("e1rm", None, with_prior=False)
            if not loadable:
                if bodyweight:
                    return fact("bodyweight", 0.0)
                if prior is not None:
                    return fact(
                        "not_loadable", _round_down(float(prior), increment)
                    )
                return fact(
                    "not_loadable", None, unknown_reason="no_working_history"
                )
            if prior is not None:
                return fact("latest_load", _round_down(float(prior), increment))
            return fact(
                "unknown", None, unknown_reason="no_e1rm_basis", with_prior=False
            )
        if not loadable and not bodyweight:
            if prior is not None:
                return fact("not_loadable", _round_down(float(prior), increment))
            return fact("not_loadable", None, unknown_reason="no_working_history")
        # A slot that does not allow top-set structure is the
        # amendment shape: the forced pick holds its prior load.
        decision = (
            str(evidence.get("decision") or "hold_load")
            if slot.get("allow_top_set")
            else "hold_load"
        )
        if prior is None:
            if bodyweight:
                return fact("double_progression", 0.0, decision=decision)
            return fact(
                "double_progression",
                None,
                decision=decision,
                unknown_reason="no_working_history",
            )
        if bodyweight and float(prior) == 0.0:
            return fact("double_progression", 0.0, decision=decision)
        raw = float(prior) + increment if decision == "add_increment" else float(prior)
        return fact(
            "double_progression", _round_down(raw, increment), decision=decision
        )

    # --- VBT calibration medians (lift, then family, then pooled) ---
    family_by_exercise = vbt_policy.get("family_by_exercise") or {}
    target_rir = vbt_policy.get("target_rir_by_exercise") or {}

    def vbt_frame(
        source_rows: list[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        frame: list[dict[str, Any]] = []
        for row in source_rows:
            family = family_by_exercise.get(str(row.get("exercise_id")))
            velocity = _num(row.get("velocity_mps"))
            reps = _num(row.get("reps"))
            if (
                not family
                or not row.get("is_working_set")
                or velocity is None
                or velocity <= 0
                or not _rir_within(
                    row.get("rir"),
                    vbt_int("fit_rir_low"),
                    vbt_int("fit_rir_high"),
                )
                or row.get("load_basis") == "unknown"
                or FLAG_REPS_TYPO in (row.get("flags") or [])
                or reps is None
                or reps < vbt_int("reps_min")
                or reps > vbt_int("reps_max")
            ):
                continue
            frame.append(
                {"row": row, "family": str(family), "reps": int(reps)}
            )
        best: dict[str, float] = {}
        for entry in frame:
            estimate = _set_e1rm(
                entry["row"],
                applicable(str(entry["row"].get("exercise_id"))),
                float(max_reliable_reps),
                float(max_usable_reps),
            )
            if estimate is not None:
                exercise_id = str(entry["row"].get("exercise_id"))
                best[exercise_id] = max(best.get(exercise_id, estimate[0]), estimate[0])
        kept: list[dict[str, Any]] = []
        for entry in frame:
            estimate = _set_e1rm(
                entry["row"],
                applicable(str(entry["row"].get("exercise_id"))),
                float(max_reliable_reps),
                float(max_usable_reps),
            )
            ceiling = best.get(str(entry["row"].get("exercise_id")))
            if (
                estimate is not None
                and ceiling is not None
                and estimate[0] < ceiling * float(min_fraction or 0.0)
            ):
                continue
            kept.append(entry)
        frame = kept
        for _ in range(max(vbt_int("outlier_passes"), 0)):
            groups: dict[tuple[str, int], list[float]] = {}
            for entry in frame:
                groups.setdefault(
                    (str(entry["row"].get("exercise_id")), entry["reps"]), []
                ).append(float(entry["row"]["velocity_mps"]))
            centres: dict[tuple[str, int], tuple[float, float]] = {}
            for key, velocities in groups.items():
                if len(velocities) < vbt_int("outlier_min_group"):
                    continue
                centre = _median(velocities)
                spread = _mad(velocities) or 0.0
                if centre is not None and spread > 0:
                    centres[key] = (centre, spread)
            before = len(frame)
            frame = [
                entry
                for entry in frame
                if (str(entry["row"].get("exercise_id")), entry["reps"])
                not in centres
                or abs(
                    float(entry["row"]["velocity_mps"])
                    - centres[
                        (str(entry["row"].get("exercise_id")), entry["reps"])
                    ][0]
                )
                <= float(outlier_k or 0.0)
                * centres[(str(entry["row"].get("exercise_id")), entry["reps"])][1]
            ]
            if len(frame) == before:
                break
        return frame

    def group_median(
        exercise_id: str, group: list[dict[str, Any]]
    ) -> float | None:
        band = target_rir.get(exercise_id)
        if not isinstance(band, Mapping):
            return None
        in_band = [
            float(entry["row"]["velocity_mps"])
            for entry in group
            if _rir_within(
                entry["row"].get("rir"), int(band["min"]), int(band["max"])
            )
        ]
        sample = in_band or [
            float(entry["row"]["velocity_mps"]) for entry in group
        ]
        median = _median(sample)
        return None if median is None else _round4(median)

    def solve_linear(
        matrix: list[list[float]], rhs: list[float]
    ) -> list[float] | None:
        size = len(rhs)
        rows = [list(row) for row in matrix]
        values = list(rhs)
        for column in range(size):
            pivot = max(
                range(column, size), key=lambda index: abs(rows[index][column])
            )
            if abs(rows[pivot][column]) < 1e-12:
                return None
            rows[column], rows[pivot] = rows[pivot], rows[column]
            values[column], values[pivot] = values[pivot], values[column]
            divisor = rows[column][column]
            for index in range(size):
                if index == column:
                    continue
                factor = rows[index][column] / divisor
                if factor == 0.0:
                    continue
                for entry in range(column, size):
                    rows[index][entry] -= factor * rows[column][entry]
                values[index] -= factor * values[column]
        return [values[index] / rows[index][index] for index in range(size)]

    def pooled_fit(group: list[dict[str, Any]]) -> dict[str, float | None] | None:
        counts: dict[int, int] = {}
        for entry in group:
            counts[entry["reps"]] = counts.get(entry["reps"], 0) + 1
        kept_reps = sorted(
            reps
            for reps, count in counts.items()
            if count >= vbt_int("pooled_min_sets_per_rep")
        )
        if len(kept_reps) < max(2, vbt_int("min_distinct_reps")):
            return None
        frame = [entry for entry in group if entry["reps"] in kept_reps]
        if len(frame) < vbt_int("min_sets_lift"):
            return None
        loads = [_num(entry["row"].get("load_kg")) for entry in frame]
        if any(load is None for load in loads):
            return None
        load_values = [float(load) for load in loads if load is not None]
        if len(set(load_values)) < vbt_int("min_distinct_loads"):
            return None
        top, bottom = max(load_values), min(load_values)
        if top <= 0 or (top - bottom) / top < float(min_span or 0.0):
            return None
        rirs = [float(entry["row"].get("rir") or 0.0) for entry in frame]
        has_rir = any(value != rirs[0] for value in rirs)
        width = 2 + (1 if has_rir else 0) + (len(kept_reps) - 1)
        normal = [[0.0] * width for _ in range(width)]
        rhs = [0.0] * width
        for index, entry in enumerate(frame):
            design = [1.0, load_values[index]]
            if has_rir:
                design.append(rirs[index])
            design.extend(
                1.0 if entry["reps"] == reps else 0.0
                for reps in kept_reps[1:]
            )
            velocity = float(entry["row"]["velocity_mps"])
            for i in range(width):
                rhs[i] += design[i] * velocity
                for j in range(width):
                    normal[i][j] += design[i] * design[j]
        beta = solve_linear(normal, rhs)
        if beta is None:
            return None
        slope = beta[1]
        if not math.isfinite(slope) or slope >= 0:
            return None
        index = 2
        rir_coef: float | None = None
        if has_rir:
            rir_coef = beta[index]
            index += 1
        per_rep = [(float(kept_reps[0]), beta[0])]
        for offset, reps in enumerate(kept_reps[1:]):
            per_rep.append((float(reps), beta[0] + beta[index + offset]))
        weights = [float(counts[reps]) for reps in kept_reps]
        total = sum(weights)
        x_bar = sum(x * w for (x, _), w in zip(per_rep, weights, strict=True)) / total
        y_bar = sum(y * w for (_, y), w in zip(per_rep, weights, strict=True)) / total
        denominator = sum(
            w * (x - x_bar) ** 2
            for (x, _), w in zip(per_rep, weights, strict=True)
        )
        if denominator <= 0:
            return None
        rep_coef = (
            sum(
                w * (x - x_bar) * (y - y_bar)
                for (x, y), w in zip(per_rep, weights, strict=True)
            )
            / denominator
        )
        if not math.isfinite(rep_coef) or rep_coef >= 0:
            return None
        intercept = y_bar - rep_coef * x_bar
        residuals = [
            float(entry["row"]["velocity_mps"])
            - (
                intercept
                + rep_coef * entry["reps"]
                + slope * load_values[position]
                + (rir_coef or 0.0) * rirs[position]
            )
            for position, entry in enumerate(frame)
        ]
        spread = _mad(residuals)
        if spread is None or not math.isfinite(spread):
            return None
        reference = _median(load_values)
        if reference is None:
            return None
        return {
            "slope": slope,
            "intercept": intercept,
            "rep_coef": rep_coef,
            "rir_coef": rir_coef,
            "reference_load": reference,
        }

    def calibrate(
        frame: list[dict[str, Any]],
    ) -> dict[tuple[str, int], float]:
        targets: dict[tuple[str, int], float] = {}
        lift_groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for entry in frame:
            lift_groups.setdefault(
                (str(entry["row"].get("exercise_id")), entry["reps"]), []
            ).append(entry)
        for (exercise_id, reps), group in lift_groups.items():
            if exercise_id not in target_rir or len(group) < vbt_int(
                "min_sets_lift"
            ):
                continue
            sessions = {str(entry["row"].get("date")) for entry in group}
            if len(sessions) < vbt_int("min_sessions_lift"):
                continue
            median = group_median(exercise_id, group)
            if median is not None:
                targets[(exercise_id, reps)] = median
        family_groups: dict[tuple[str, int], list[dict[str, Any]]] = {}
        for entry in frame:
            family_groups.setdefault((entry["family"], entry["reps"]), []).append(
                entry
            )
        for (_, reps), group in family_groups.items():
            if len(group) < vbt_int("min_sets_family"):
                continue
            for exercise_id in {
                str(entry["row"].get("exercise_id")) for entry in group
            }:
                if exercise_id not in target_rir or (exercise_id, reps) in targets:
                    continue
                median = group_median(exercise_id, group)
                if median is not None:
                    targets[(exercise_id, reps)] = median
        for exercise_id in target_rir:
            group = [
                entry
                for entry in frame
                if str(entry["row"].get("exercise_id")) == exercise_id
            ]
            if not group:
                continue
            pooled = pooled_fit(group)
            if pooled is None:
                continue
            band = target_rir[exercise_id]
            rir_mid = (float(band["min"]) + float(band["max"])) / 2.0
            for reps in range(
                max(1, vbt_int("reps_min")), vbt_int("reps_max") + 1
            ):
                if (exercise_id, reps) in targets:
                    continue
                value = (
                    float(pooled["intercept"] or 0.0)
                    + float(pooled["slope"] or 0.0)
                    * float(pooled["reference_load"] or 0.0)
                    + float(pooled["rep_coef"] or 0.0) * reps
                    + float(pooled["rir_coef"] or 0.0) * rir_mid
                )
                if math.isfinite(value) and value > 0:
                    targets[(exercise_id, reps)] = _round4(value)
        return targets

    dated_vbt = [
        row
        for row in vbt_sets
        if (_parse_iso_date(row.get("date")) or session_date) <= session_date
    ]
    cutoff = session_date - dt.timedelta(days=vbt_int("window_days"))
    recent_vbt = [
        row
        for row in dated_vbt
        if (_parse_iso_date(row.get("date")) or session_date) >= cutoff
    ]
    full_targets = calibrate(vbt_frame(dated_vbt))
    recent_targets = (
        {}
        if not recent_vbt or len(recent_vbt) == len(dated_vbt)
        else calibrate(vbt_frame(recent_vbt))
    )

    def vbt_lookup(exercise_id: str, reps: int) -> float | None:
        return recent_targets.get(
            (exercise_id, reps), full_targets.get((exercise_id, reps))
        )

    def ratio_score(ratio: float, tolerance: float) -> float:
        return min(1.0, max(0.0, 0.5 + (ratio - 1.0) / (2.0 * tolerance)))

    def derive_lift(
        exercise_id: str,
    ) -> tuple[dict[str, float], int, str | None]:
        lift_policy = history.get("lift_policy") or {}
        if not lift_policy.get("enabled"):
            return {}, 0, None
        group = [
            row
            for row in lift_sets
            if row.get("is_working_set")
            and in_group(exercise_id, str(row.get("exercise_id")))
            and (_parse_iso_date(row.get("date")) or session_date)
            <= session_date
        ]
        if not group:
            return {}, 0, None
        last_date = max(str(row.get("date")) for row in group)
        last = [row for row in group if str(row.get("date")) == last_date]
        components: dict[str, float] = {}
        estimates = [
            estimate[0]
            for row in last
            if (
                estimate := _set_e1rm(
                    row,
                    applicable(str(row.get("exercise_id"))),
                    float(max_reliable_reps),
                    float(max_usable_reps),
                )
            )
            is not None
        ]
        if estimates:
            last_day = _parse_iso_date(last_date) or session_date
            prior_start = last_day - dt.timedelta(
                days=int(load_adjustment_settings.get("lift_prior_window_days") or 0)
            )
            prior = [
                estimate[0]
                for row in group
                if prior_start
                <= (_parse_iso_date(row.get("date")) or session_date)
                < last_day
                and (
                    estimate := _set_e1rm(
                        row,
                        applicable(str(row.get("exercise_id"))),
                        float(max_reliable_reps),
                        float(max_usable_reps),
                    )
                )
                is not None
            ]
            baseline = _median(prior)
            if baseline is not None and baseline > 0:
                components["e1rm"] = ratio_score(
                    max(estimates) / baseline,
                    float(load_adjustment_settings["lift_e1rm_tolerance"]),
                )
        rirs = [
            float(row["rir"]) for row in last if row.get("rir") is not None
        ]
        if rirs:
            mean = sum(rirs) / len(rirs)
            components["rir"] = min(
                1.0,
                max(
                    0.0,
                    0.5
                    + (
                        mean
                        - float(load_adjustment_settings["lift_rir_reference"])
                    )
                    / 5.0,
                ),
            )
        ratios: list[float] = []
        for row in last:
            velocity = _num(row.get("velocity_mps"))
            reps = _num(row.get("reps"))
            if velocity is None or velocity <= 0 or reps is None:
                continue
            target = vbt_lookup(exercise_id, int(reps))
            if target:
                ratios.append(velocity / target)
        if ratios:
            components["vbt"] = ratio_score(
                sum(ratios) / len(ratios),
                float(load_adjustment_settings["lift_velocity_tolerance"]),
            )
        return components, len(last), last_date

    # --- Continuity calibration fit ---
    days: dict[str, dict[dt.date, float]] = {}
    for row in continuity_sets:
        if not row.get("is_working_set"):
            continue
        day = _parse_iso_date(row.get("date"))
        if day is None or day > session_date:
            continue
        estimate = _set_e1rm(
            row,
            applicable(str(row.get("exercise_id"))),
            float(max_reliable_reps),
            float(max_usable_reps),
        )
        if estimate is None:
            continue
        exercise_days = days.setdefault(str(row.get("exercise_id")), {})
        exercise_days[day] = max(exercise_days.get(day, estimate[0]), estimate[0])
    returns: list[list[float]] = [[], [], []]
    short_gap = int(modifiers.get("continuity_short_gap_days") or 0)
    medium_gap = int(modifiers.get("continuity_medium_gap_days") or 0)
    long_gap = int(modifiers.get("continuity_long_gap_days") or 0)
    for exercise_id in sorted(days):
        sessions = sorted(days[exercise_id].items())
        for (previous_day, before), (current_day, after) in zip(
            sessions, sessions[1:], strict=False
        ):
            gap = (current_day - previous_day).days
            if (
                gap < short_gap
                or gap > int(continuity_policy.get("max_gap_days") or 0)
                or before <= 0
            ):
                continue
            band = 2 if gap >= long_gap else 1 if gap >= medium_gap else 0
            ratio = after / before
            if float(min_ratio or 0.0) <= ratio <= float(max_ratio or 0.0):
                returns[band].append(ratio)
    n_total = sum(len(values) for values in returns)
    state = int(continuity_policy.get("seed") or 0) & ((1 << 64) - 1)

    def next_index(size: int) -> int:
        nonlocal state
        state = (state + 0x9E3779B97F4A7C15) & ((1 << 64) - 1)
        value = state
        value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & ((1 << 64) - 1)
        value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & ((1 << 64) - 1)
        return (value ^ (value >> 31)) % size

    def quantile(ordered: list[float], q: float) -> float:
        if len(ordered) == 1:
            return ordered[0]
        position = q * (len(ordered) - 1)
        low = int(position)
        fraction = position - low
        if low + 1 >= len(ordered):
            return ordered[-1]
        return ordered[low] + fraction * (ordered[low + 1] - ordered[low])

    fixed = [
        1.0,
        float(modifiers.get("continuity_medium_multiplier") or 0.0),
        float(modifiers.get("continuity_long_multiplier") or 0.0),
    ]
    bands: dict[str, dict[str, Any]] = {}
    for band, name in enumerate(("short", "medium", "long")):
        values = returns[band]
        count = len(values)
        median = _median(values)
        samples = int(continuity_policy.get("bootstrap_samples") or 0)
        if count > 0 and samples > 0:
            estimates = sorted(
                _median([values[next_index(count)] for _ in range(count)]) or 0.0
                for _ in range(samples)
            )
            alpha = (1.0 - float(confidence or 0.0)) / 2.0
            low = quantile(estimates, alpha)
            high = quantile(estimates, 1.0 - alpha)
        else:
            low = high = None
        min_band = int(continuity_policy.get("min_returns_per_band") or 0)
        min_total = int(continuity_policy.get("min_total_returns") or 0)
        if count < min_band or n_total < min_total:
            status = "insufficient"
            reason = (
                f"{count} return(s) in this band, {n_total} total; "
                f"need {min_band}/{min_total}; fixed rule kept"
            )
        elif low is None or high is None or high - low > float(max_ci or 0.0):
            status = "uncertain"
            reason = "bootstrap interval is too wide; fixed rule kept"
        elif not continuity_policy.get("enabled"):
            status = "disabled"
            reason = "calibration disabled; fixed rule kept"
        elif not continuity_policy.get("apply"):
            status = "report_only"
            reason = "calibration report only; fixed rule kept"
        else:
            status = "applied"
            reason = ""
        factor: float | None = None
        if status == "applied":
            median_value = median if median is not None else fixed[band]
            candidate = (
                median_value
                if continuity_policy.get("allow_relax_fixed")
                else min(median_value, fixed[band])
            )
            clamped = min(1.0, max(float(floor or 0.0), candidate))
            if (
                not continuity_policy.get("allow_relax_fixed")
                and median_value > fixed[band]
            ):
                status = "relax_blocked"
                reason = (
                    "model suggests less reduction than the fixed rule; "
                    "fixed rule kept"
                )
            elif abs(clamped - fixed[band]) < 1e-9:
                status = "equals_fixed"
                reason = "calibrated factor equals the fixed rule"
            else:
                reason = (
                    f"calibrated from {count} return(s); "
                    f"CI {low or 0.0:.3f}-{high or 0.0:.3f}"
                )
                factor = _round4(clamped)
        bands[name] = {
            "status": status,
            "factor": factor,
            "n": count,
            "median": median,
            "ci_low": low,
            "ci_high": high,
            "reason": reason,
        }
    prepared.setdefault("modifiers", {})["continuity_calibration"] = {
        "bands": bands,
        "n_total": n_total,
        "confidence": float(confidence or 0.0),
        "enabled": bool(continuity_policy.get("enabled")),
        "apply": bool(continuity_policy.get("apply")),
        "min_returns_per_band": int(
            continuity_policy.get("min_returns_per_band") or 0
        ),
        "min_total_returns": int(continuity_policy.get("min_total_returns") or 0),
        "max_ci_width": float(max_ci or 0.0),
        "factor_floor": float(floor or 0.0),
        "allow_relax_fixed": bool(continuity_policy.get("allow_relax_fixed")),
    }

    exercise_ids = sorted(
        {
            str(candidate.get("exercise_id"))
            for slot in prepared.get("slots") or []
            if isinstance(slot, Mapping)
            for candidate in slot.get("candidates") or []
            if isinstance(candidate, Mapping)
        }
    )
    basis_by_exercise = {eid: derive_basis(eid) for eid in exercise_ids}
    evidence_by_exercise = {eid: derive_evidence(eid) for eid in exercise_ids}
    lift_by_exercise = {eid: derive_lift(eid) for eid in exercise_ids}
    for slot in prepared.get("slots") or []:
        if not isinstance(slot, dict):
            continue
        for candidate in slot.get("candidates") or []:
            if not isinstance(candidate, dict):
                continue
            exercise_id = str(candidate.get("exercise_id"))
            days_before = sorted(
                {
                    str(day)[:10]
                    for day in candidate_days.get(exercise_id) or []
                    if (_parse_iso_date(day) or session_date) < session_date
                }
            )
            candidate["dwell_count"] = int(dwell_counts.get(exercise_id, 0))
            candidate["last_choice_date"] = days_before[-1] if days_before else None
            basis, decay = basis_by_exercise[exercise_id]
            candidate["e1rm_basis"] = basis
            candidate["decay_factor"] = decay
            components, n_sets, last_date = lift_by_exercise[exercise_id]
            load_adjustment = candidate.setdefault("load_adjustment", {})
            if isinstance(load_adjustment, dict):
                load_adjustment["lift_components"] = components
                load_adjustment["lift_n_sets"] = n_sets
                load_adjustment["lift_last_date"] = last_date
            candidate["load_fact"] = derive_load_fact(
                slot, candidate, evidence_by_exercise[exercise_id]
            )


def _prepare_safety(prepared: dict[str, Any]) -> None:
    """Re-derive the v19 safety facts from the raw rows/policy.

    Independent restatement of the README safety contract (issue
    #98 PR 2): known-as-of injury/modifier state vs dated
    back-flare state, mild/full severity from the supplied
    boundary, direct/indirect/irritant exclusion, injury ceiling,
    latest suitability rating with supplied defaults, constraint
    chains on declared dates, pattern disablement/power, and the
    back-flare treatment precedence. Malformed safety policy or
    rows raise, exactly as a document the core would reject.
    """
    safety = prepared.get("safety")
    if not isinstance(safety, Mapping):
        raise ValueError("input safety must be an object")
    session = prepared.get("session") or {}
    day_text = str(session.get("date") or "")
    day = _parse_iso_date(day_text)
    if day is None:
        raise ValueError(f"session.date {day_text!r} is not an ISO date")
    policy = safety.get("flare_policy") or {}
    mild_max = policy.get("mild_max_level")
    full_min = policy.get("full_min_level")
    if (
        not isinstance(mild_max, int) or isinstance(mild_max, bool)
        or not isinstance(full_min, int) or isinstance(full_min, bool)
        or mild_max < 1 or full_min != mild_max + 1 or full_min > 3
        or not policy.get("back_region")
    ):
        raise ValueError("safety.flare_policy severity boundary is malformed")
    ceiling_policy = safety.get("load_ceiling") or {}
    for name in ("direct", "indirect"):
        value = _num(ceiling_policy.get(name))
        if value is None or not 0.0 < value <= 1.0:
            raise ValueError(f"safety.load_ceiling.{name} must be in (0, 1]")

    def severity(level: int) -> str:
        if level == 0:
            return "none"
        return "mild" if level <= mild_max else "full"

    symptom_rows = safety.get("symptom_rows") or []
    seen_logs: set[Any] = set()
    for row in symptom_rows:
        if row.get("log_id") in seen_logs:
            raise ValueError(f"duplicate symptom log_id {row.get('log_id')!r}")
        seen_logs.add(row.get("log_id"))
        level = row.get("level")
        if not isinstance(level, int) or isinstance(level, bool) or not 0 <= level <= 3:
            raise ValueError(f"symptom level {level!r} is off the scale")
        if _parse_iso_date(str(row.get("logged_on") or "")) is None or _parse_iso_date(
            str(row.get("recorded_on") or "")
        ) is None:
            raise ValueError("symptom row has a malformed date")

    def latest_symptom(region: str, known_as_of: bool) -> Mapping[str, Any] | None:
        deduped: dict[tuple[str, str], Mapping[str, Any]] = {}
        for row in symptom_rows:
            if str(row.get("region") or "").lower() != region:
                continue
            if str(row.get("logged_on")) > day_text:
                continue
            if known_as_of and str(row.get("recorded_on")) > day_text:
                continue
            key = (str(row.get("logged_on")), str(row.get("timing")))
            current = deduped.get(key)
            if current is None or int(row["log_id"]) > int(current["log_id"]):
                deduped[key] = row
        if not deduped:
            return None
        return max(
            deduped.values(),
            key=lambda row: (str(row.get("logged_on")), int(row["log_id"])),
        )

    region_policies = safety.get("injury_regions") or []
    seen_regions: set[str] = set()
    active: list[tuple[Mapping[str, Any], str]] = []
    for region in region_policies:
        name = str(region.get("region") or "")
        if not name or name in seen_regions:
            raise ValueError(f"empty or duplicate injury region {name!r}")
        seen_regions.add(name)
        max_age = region.get("max_entry_age_days")
        if not isinstance(max_age, int) or isinstance(max_age, bool) or max_age <= 0:
            raise ValueError(f"{name} max_entry_age_days must be positive")
        if not region.get("signal_enabled"):
            continue
        latest = latest_symptom(name, known_as_of=True)
        if latest is None or int(latest["level"]) == 0:
            continue
        logged = _parse_iso_date(str(latest["logged_on"]))
        if logged is not None and (day - logged).days <= max_age:
            active.append((region, severity(int(latest["level"]))))

    settings = prepared.setdefault("settings", {})
    preference = settings.setdefault("injury_preference", {})
    preference["active_regions"] = [str(region["region"]) for region, _ in active]

    back_region = str(policy["back_region"])
    if back_region not in seen_regions:
        raise ValueError(
            f"safety.flare_policy.back_region {back_region!r} is not a configured injury region"
        )
    known_back = latest_symptom(back_region, known_as_of=True)
    modifiers = prepared.setdefault("modifiers", {})
    modifiers["flare"] = (
        None
        if known_back is None
        else {
            "level": int(known_back["level"]),
            "severity": severity(int(known_back["level"])),
        }
    )
    dated_back = latest_symptom(back_region, known_as_of=False)
    dated_flare = dated_back is not None and int(dated_back["level"]) > 0
    prepared["back_flare"] = (
        {
            "level": int(dated_back["level"]),
            "severity": severity(int(dated_back["level"])),
            "on": str(dated_back["logged_on"]),
            "erector_sets": policy.get("erector_sets"),
            "erector_dose": policy.get("erector_dose"),
        }
        if dated_flare and dated_back is not None
        else None
    )

    defaults = safety.get("suitability_defaults") or {}
    suitability: dict[str, dict[str, bool]] = {}
    rated_on: dict[str, str] = {}
    seen_ratings: set[tuple[str, str]] = set()
    for row in safety.get("suitability_rows") or []:
        exercise_id = str(row.get("exercise_id") or "")
        rated = str(row.get("rated_on") or "")
        if _parse_iso_date(rated) is None:
            raise ValueError(f"suitability rated_on {rated!r} is malformed")
        if (exercise_id, rated) in seen_ratings:
            raise ValueError(f"duplicate suitability rating for {exercise_id!r}")
        seen_ratings.add((exercise_id, rated))
        if rated > day_text or rated_on.get(exercise_id, "") >= rated:
            continue
        rated_on[exercise_id] = rated
        suitability[exercise_id] = {
            key: bool(defaults.get(key)) if row.get(key) is None else bool(row.get(key))
            for key in ("can_do", "will_do", "feels_bad")
        }

    constraint_rows = safety.get("constraint_rows") or []
    seen_constraints: set[Any] = set()
    successors: dict[Any, Mapping[str, Any]] = {}
    for row in constraint_rows:
        if row.get("constraint_id") in seen_constraints:
            raise ValueError(f"duplicate constraint_id {row.get('constraint_id')!r}")
        seen_constraints.add(row.get("constraint_id"))
        parent = row.get("supersedes_constraint_id")
        if parent is not None:
            if parent in successors:
                raise ValueError(f"constraint {parent!r} has more than one successor")
            successors[parent] = row
        for name in ("since", "settled_on", "recorded_on"):
            value = row.get(name)
            if value is not None and _parse_iso_date(str(value)) is None:
                raise ValueError(f"constraint {name} date is malformed")

    def constraint_start(row: Mapping[str, Any]) -> str:
        if row.get("retired"):
            return str(row.get("recorded_on"))
        return str(row.get("since") or "0000-01-01")

    in_force: list[Mapping[str, Any]] = []
    for row in constraint_rows:
        if row.get("retired") or constraint_start(row) > day_text:
            continue
        ends = [str(row["settled_on"])] if row.get("settled_on") else []
        successor = successors.get(row.get("constraint_id"))
        if successor is not None:
            ends.append(constraint_start(successor))
        if ends and day_text >= min(ends):
            continue
        in_force.append(row)
    in_force.sort(key=lambda row: int(row["constraint_id"]))

    patterns = safety.get("patterns") or {}
    if "excluded_regions" in ceiling_policy:
        raise ValueError(
            "safety.load_ceiling.excluded_regions was removed; "
            "the generic ceiling skips flare_policy.back_region"
        )

    def link_matches(clause: Any, candidate: Mapping[str, Any]) -> bool:
        clause = clause or {}
        if candidate.get("exercise_id") in (clause.get("exercises") or []):
            return True
        pattern = candidate.get("pattern")
        if pattern is not None and pattern in (clause.get("patterns") or []):
            return True
        muscles = candidate.get("primary_muscles") or []
        if any(muscle in muscles for muscle in clause.get("muscles") or []):
            return True
        flags = candidate.get("taxonomy_flags") or []
        return any(flag in flags for flag in clause.get("flags") or [])

    for slot in prepared.get("slots") or []:
        if not isinstance(slot, dict):
            continue
        scheme = slot.get("scheme") or {}
        for candidate in slot.get("candidates") or []:
            if not isinstance(candidate, dict):
                continue
            exercise_id = str(candidate.get("exercise_id") or "")
            pattern = candidate.get("pattern")
            candidate["suitability"] = suitability.get(exercise_id)
            veto = next(
                (
                    row
                    for row in in_force
                    if row.get("severity") == "hard_exclude"
                    and (
                        exercise_id in (row.get("forbidden_exercises") or [])
                        or (
                            pattern is not None
                            and pattern in (row.get("forbidden_patterns") or [])
                        )
                    )
                ),
                None,
            )
            candidate["vetoed"] = veto is not None
            candidate["veto_reason"] = (
                f"hard_exclude constraint {veto['constraint_id']} "
                f"({veto.get('kind')} {veto.get('region')})"
                if veto is not None
                else None
            )
            entry = patterns.get(pattern) if pattern is not None else None
            candidate["pattern_disabled"] = not bool(entry and entry.get("enabled"))
            candidate["injury_excluded"] = any(
                link_matches(region.get("irritants"), candidate)
                or (
                    link_matches(region.get("direct"), candidate)
                    if level == "mild"
                    else link_matches(region.get("direct"), candidate)
                    or link_matches(region.get("indirect"), candidate)
                )
                for region, level in active
            )
            candidate["injury_regions"] = sorted(
                str(region["region"])
                for region, _ in active
                if link_matches(region.get("direct"), candidate)
                or link_matches(region.get("indirect"), candidate)
            )
            ceiling = 1.0
            for region, _ in active:
                if str(region["region"]) == back_region:
                    continue
                if link_matches(region.get("direct"), candidate):
                    ceiling = min(ceiling, float(ceiling_policy["direct"]))
                elif link_matches(region.get("indirect"), candidate):
                    ceiling = min(ceiling, float(ceiling_policy["indirect"]))
            load_adjustment = candidate.setdefault("load_adjustment", {})
            if isinstance(load_adjustment, dict):
                load_adjustment["injury_ceiling"] = ceiling
            power = bool(scheme.get("power")) or bool(entry and entry.get("power"))
            override = slot.get("flare_override")
            if not dated_flare or power:
                treatment = "none"
            elif override == "erector_dose" or candidate.get("direct_erector"):
                treatment = "dose"
            elif (
                override == "hold_effort"
                or slot.get("essential")
                or "high_fatigue_spinal" in (candidate.get("taxonomy_flags") or [])
            ):
                treatment = "hold"
            else:
                treatment = "none"
            candidate["back_flare_policy"] = treatment


def _prepare_volume(prepared: dict[str, Any]) -> None:
    """Re-derive the v22 volume/exposure/spinal facts from raw rows.

    Independent restatement of the README volume-history contract
    (issue #98 PR 4): the weekly ledger constraint (done/target/
    band), under-MEV group judgements with injury-blocked regions,
    the acute:chronic exposure signal/groups/abstentions, MRV
    prior sets, and the spinal week/prior cost/mix/spent are all
    recomputed from ``history.continuity_sets`` plus the raw
    ``volume`` rows/policy. Supplied derived fields are malformed
    (they are not on the wire), and malformed policy or rows raise,
    exactly as a document the core would reject. Policy values are
    read from the document, never from a compiled copy.
    """
    volume = prepared.get("volume")
    if not isinstance(volume, Mapping):
        raise ValueError("input volume must be an object")
    session = prepared.get("session") or {}
    day = _parse_iso_date(session.get("date"))
    if day is None or len(str(session.get("date"))) != 10:
        raise ValueError("session.date is not an ISO date")
    constraints = prepared.get("constraints")
    if not isinstance(constraints, dict):
        raise ValueError("input constraints must be an object")
    under_mev = prepared.get("under_mev")
    if not isinstance(under_mev, dict):
        raise ValueError("input under_mev must be an object")
    trims = prepared.get("trims")
    if not isinstance(trims, dict):
        raise ValueError("input trims must be an object")

    def supplied(obj: Any, fields: tuple[str, ...], where: str) -> None:
        if isinstance(obj, Mapping):
            for field in fields:
                if field in obj:
                    raise ValueError(
                        f"{where}.{field} is core-derived and must not be supplied"
                    )

    spinal_constraint = constraints.get("spinal")
    volume_constraint = constraints.get("volume")
    if not isinstance(spinal_constraint, dict) or not isinstance(
        volume_constraint, dict
    ):
        raise ValueError("input constraints spinal/volume must be objects")
    supplied(spinal_constraint, ("spent",), "constraints.spinal")
    supplied(
        volume_constraint,
        ("band_low_total_sets", "band_high_total_sets"),
        "constraints.volume",
    )
    for group in volume_constraint.get("groups") or []:
        supplied(group, ("target_sets", "done_sets"), "constraints.volume.groups[]")
    supplied(under_mev, ("groups",), "under_mev")
    exposure_trim = trims.get("exposure")
    mrv_trim = trims.get("mrv")
    spinal_trim = trims.get("spinal")
    if (
        not isinstance(exposure_trim, dict)
        or not isinstance(mrv_trim, dict)
        or not isinstance(spinal_trim, dict)
    ):
        raise ValueError("input trims exposure/mrv/spinal must be objects")
    supplied(
        exposure_trim, ("signal", "ratio", "abstain", "groups"), "trims.exposure"
    )
    for group in mrv_trim.get("groups") or []:
        supplied(group, ("prior_sets",), "trims.mrv.groups[]")
    supplied(spinal_trim, ("week", "prior_cost", "prior_mix"), "trims.spinal")

    def finite(value: Any) -> float | None:
        number = _num(value)
        return number if number is not None and math.isfinite(number) else None

    def nonneg(value: Any, where: str) -> float:
        number = finite(value)
        if number is None or number < 0.0:
            raise ValueError(f"{where} must be a finite non-negative number")
        return number

    def positive_int(value: Any, where: str) -> int:
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"{where} must be a positive integer")
        return value

    policy = volume.get("policy")
    if not isinstance(policy, Mapping):
        raise ValueError("volume.policy must be an object")
    ledger_policy = policy.get("volume")
    budget_policy = policy.get("budget")
    exposure_policy = policy.get("exposure")
    spinal_policy = policy.get("spinal")
    if (
        not isinstance(ledger_policy, Mapping)
        or not isinstance(budget_policy, Mapping)
        or not isinstance(exposure_policy, Mapping)
        or not isinstance(spinal_policy, Mapping)
    ):
        raise ValueError("volume.policy volume/budget/exposure/spinal must be objects")

    supplied(
        ledger_policy,
        ("keys", "managed_keys"),
        "volume.policy.volume",
    )
    def target_rows(name: str) -> list[tuple[str, float]]:
        rows = budget_policy.get(name)
        if (
            not isinstance(rows, list)
            or not rows
            or any(not isinstance(row, Mapping) for row in rows)
        ):
            raise ValueError(
                f"volume.policy.budget.{name} must be a non-empty list of objects"
            )
        parsed: list[tuple[str, float]] = []
        for row in rows:
            group = str(row.get("group") or "")
            if not group:
                raise ValueError(f"volume.policy.budget.{name} group must be non-empty")
            parsed.append((group, nonneg(row.get("sets"), f"budget {name} sets")))
        return parsed

    weekly_target = target_rows("weekly_target")
    keys = [group for group, _sets in weekly_target]
    if len(set(keys)) != len(keys):
        raise ValueError("volume.policy.budget.weekly_target repeats a group")
    weekly_target_effective = target_rows("weekly_target_effective")
    if [group for group, _sets in weekly_target_effective] != keys:
        raise ValueError(
            "volume.policy.budget.weekly_target_effective must list the ledger keys in order"
        )
    positive_int(ledger_policy.get("window_weeks"), "volume window_weeks")
    under_weeks = positive_int(
        ledger_policy.get("under_mev_weeks"), "volume under_mev_weeks"
    )
    coverage = ledger_policy.get("ledger_coverage")
    if coverage not in ("unknown", "complete"):
        raise ValueError("volume ledger_coverage must be unknown or complete")
    for part, where in (
        (ledger_policy, "volume.policy.volume"),
        (budget_policy, "volume.policy.budget"),
    ):
        if part.get("set_accounting") not in ("hard", "effective"):
            raise ValueError(f"{where}.set_accounting must be hard or effective")

    landmarks: list[dict[str, Any]] = []
    seen_landmarks: set[str] = set()
    for row in ledger_policy.get("landmarks") or []:
        if not isinstance(row, Mapping) or not str(row.get("group") or ""):
            raise ValueError("volume landmark group must be non-empty")
        group = str(row["group"])
        if group in seen_landmarks:
            raise ValueError(f"duplicate volume landmark {group!r}")
        seen_landmarks.add(group)
        landmarks.append(
            {
                "group": group,
                "mev": nonneg(row.get("mev"), f"landmark {group} mev"),
                "mav_low": nonneg(row.get("mav_low"), f"landmark {group} mav_low"),
                "mav_high": nonneg(
                    row.get("mav_high"), f"landmark {group} mav_high"
                ),
                "mrv": nonneg(row.get("mrv"), f"landmark {group} mrv"),
            }
        )
    landmark_by_group = {row["group"]: row for row in landmarks}
    if not landmark_by_group:
        raise ValueError("volume.policy.volume.landmarks must not be empty")
    unknown_landmarks = sorted(set(landmark_by_group) - set(keys))
    if unknown_landmarks:
        raise ValueError(
            "volume landmarks must be ledger keys in budget.weekly_target: "
            f"{unknown_landmarks}"
        )
    managed = [key for key in keys if key in landmark_by_group]
    if set(managed) != set(landmark_by_group):
        raise ValueError("volume managed groups must be exactly the landmark groups")

    pattern_keys_raw = ledger_policy.get("pattern_volume_keys")
    if not isinstance(pattern_keys_raw, Mapping):
        raise ValueError("volume pattern_volume_keys must be an object")
    pattern_keys: dict[str, str] = {}
    for pattern, key in pattern_keys_raw.items():
        if not str(pattern) or not str(key or ""):
            raise ValueError("volume pattern_volume_keys entries must be non-empty")
        pattern_keys[str(pattern)] = str(key)

    def indirect(part: Mapping[str, Any], where: str) -> dict[str, list[tuple[str, float]]]:
        rows = part.get("indirect_by_group")
        if not isinstance(rows, list):
            raise ValueError(f"{where}.indirect_by_group must be a list")
        parsed: dict[str, list[tuple[str, float]]] = {}
        for row in rows:
            if not isinstance(row, Mapping) or not str(row.get("group") or ""):
                raise ValueError(f"{where} indirect group must be non-empty")
            group = str(row["group"])
            if group in parsed:
                raise ValueError(f"duplicate {where} indirect group {group!r}")
            targets: list[tuple[str, float]] = []
            seen: set[str] = set()
            for target in row.get("targets") or []:
                if not isinstance(target, Mapping) or not str(
                    target.get("group") or ""
                ):
                    raise ValueError(f"{where} indirect target must be non-empty")
                name = str(target["group"])
                if name == group:
                    raise ValueError(f"{where} indirect credit must not target itself")
                if name in seen:
                    raise ValueError(f"duplicate {where} indirect target {name!r}")
                seen.add(name)
                targets.append(
                    (name, nonneg(target.get("weight"), f"{where} indirect weight"))
                )
            parsed[group] = targets
        return parsed

    volume_indirect = indirect(ledger_policy, "volume.policy.volume")
    budget_indirect = indirect(budget_policy, "volume.policy.budget")

    acute_days = positive_int(exposure_policy.get("acute_days"), "exposure acute_days")
    chronic_days = positive_int(
        exposure_policy.get("chronic_days"), "exposure chronic_days"
    )
    effort_max_rir = exposure_policy.get("effort_max_rir")
    if not isinstance(effort_max_rir, int) or isinstance(effort_max_rir, bool):
        raise ValueError("exposure effort_max_rir must be an integer")
    min_sessions = exposure_policy.get("min_sessions")
    if (
        not isinstance(min_sessions, int)
        or isinstance(min_sessions, bool)
        or min_sessions < 0
    ):
        raise ValueError("exposure min_sessions must be a non-negative integer")
    min_coverage = finite(exposure_policy.get("min_coverage"))
    if min_coverage is None or not 0.0 <= min_coverage <= 1.0:
        raise ValueError("exposure min_coverage must be within [0, 1]")
    high_ratio = finite(exposure_policy.get("high_ratio"))
    low_ratio = finite(exposure_policy.get("low_ratio"))
    if high_ratio is None or high_ratio <= 0 or low_ratio is None or low_ratio <= 0:
        raise ValueError("exposure ratios must be finite and positive")
    gap_days = exposure_policy.get("gap_days")
    if not isinstance(gap_days, int) or isinstance(gap_days, bool) or gap_days < 0:
        raise ValueError("exposure gap_days must be a non-negative integer")

    spinal_costs_raw = spinal_policy.get("costs")
    if not isinstance(spinal_costs_raw, Mapping):
        raise ValueError("volume.policy.spinal.costs must be an object")
    spinal_costs = {
        str(name): nonneg(value, f"spinal cost {name}")
        for name, value in spinal_costs_raw.items()
    }
    excluded_patterns = spinal_policy.get("excluded_patterns")
    if not isinstance(excluded_patterns, list) or any(
        not str(item) for item in excluded_patterns
    ) or len(set(map(str, excluded_patterns))) != len(excluded_patterns):
        raise ValueError("spinal excluded_patterns must hold unique non-empty patterns")
    excluded = {str(item) for item in excluded_patterns}

    # Raw rows: breaks (with cancellation closure stated, not
    # inferred), deload dates, exemptions, exercise projection.
    breaks: list[dict[str, Any]] = []
    break_ids: set[int] = set()
    for row in volume.get("breaks") or []:
        if not isinstance(row, Mapping):
            raise ValueError("volume breaks must be objects")
        break_id = row.get("break_id")
        if (
            not isinstance(break_id, int)
            or isinstance(break_id, bool)
            or break_id in break_ids
        ):
            raise ValueError(f"duplicate or malformed break_id {break_id!r}")
        break_ids.add(break_id)
        starts = _parse_iso_date(row.get("starts_on"))
        ends = _parse_iso_date(row.get("ends_on"))
        if starts is None or ends is None or ends < starts:
            raise ValueError(f"break {break_id} dates are malformed")
        cancels = row.get("cancels_break_id")
        if cancels is not None and (
            not isinstance(cancels, int) or isinstance(cancels, bool)
        ):
            raise ValueError(f"break {break_id} cancels_break_id is malformed")
        if cancels == break_id:
            raise ValueError(f"break {break_id} cancels itself")
        breaks.append(
            {"id": break_id, "starts": starts, "ends": ends, "cancels": cancels}
        )
    for row in breaks:
        if row["cancels"] is not None and row["cancels"] not in break_ids:
            raise ValueError(f"break {row['id']} cancels an unsupplied break")
    cancelled_ids = {row["cancels"] for row in breaks if row["cancels"] is not None}
    active_breaks = [
        row
        for row in breaks
        if row["cancels"] is None and row["id"] not in cancelled_ids
    ]

    deload_dates: list[dt.date] = []
    for value in volume.get("deload_applied_dates") or []:
        parsed = _parse_iso_date(value)
        if parsed is None or len(str(value)) != 10:
            raise ValueError(f"deload applied date {value!r} is malformed")
        deload_dates.append(parsed)

    exemptions: list[tuple[dt.date, str, int]] = []
    for row in volume.get("exemptions") or []:
        if not isinstance(row, Mapping):
            raise ValueError("volume exemptions must be objects")
        effective = _parse_iso_date(row.get("effective_on"))
        sets = row.get("sets")
        if (
            effective is None
            or not str(row.get("pattern") or "")
            or not isinstance(sets, int)
            or isinstance(sets, bool)
            or sets < 0
        ):
            raise ValueError("volume exemption row is malformed")
        exemptions.append((effective, str(row["pattern"]), sets))

    projection_raw = volume.get("exercise_projection")
    if not isinstance(projection_raw, Mapping):
        raise ValueError("volume.exercise_projection must be an object")
    projection: dict[str, dict[str, Any]] = {}
    for exercise_id, row in projection_raw.items():
        if not str(exercise_id) or not isinstance(row, Mapping):
            raise ValueError("volume exercise_projection entries must be objects")
        pattern = row.get("pattern")
        key = row.get("volume_target_key")
        if pattern is not None and not isinstance(pattern, str):
            raise ValueError(f"projection {exercise_id} pattern is malformed")
        if key is not None and not isinstance(key, str):
            raise ValueError(f"projection {exercise_id} volume_target_key is malformed")
        if pattern is None or pattern == "":
            want_key = None
        elif pattern == "unknown":
            want_key = "unknown"
        else:
            want_key = pattern_keys.get(pattern)
        if key != want_key:
            raise ValueError(
                f"projection {exercise_id} volume_target_key disagrees with "
                "pattern_volume_keys"
            )
        cost = row.get("spinal_cost")
        projection[str(exercise_id)] = {
            "pattern": pattern,
            "key": key,
            "muscles": [str(m) for m in row.get("primary_muscles") or []],
            "flags": [str(f) for f in row.get("taxonomy_flags") or []],
            "high_fatigue": bool(row.get("high_fatigue_spinal")),
            "spinal_cost": None if cost is None else nonneg(cost, "projection spinal_cost"),
        }

    # Supplied group orderings state policy order; anything else is
    # a document the core would reject.
    constraint_groups = volume_constraint.get("groups")
    if not isinstance(constraint_groups, list) or [
        str(g.get("group")) for g in constraint_groups if isinstance(g, Mapping)
    ] != managed or len(constraint_groups) != len(managed):
        raise ValueError("constraints.volume.groups must list the managed keys in order")
    mrv_groups = mrv_trim.get("groups")
    if not isinstance(mrv_groups, list) or [
        str(g.get("group")) for g in mrv_groups if isinstance(g, Mapping)
    ] != [row["group"] for row in landmarks] or len(mrv_groups) != len(landmarks):
        raise ValueError("trims.mrv.groups must list the landmarks in order")
    for supplied_group, landmark in zip(mrv_groups, landmarks, strict=True):
        if supplied_group.get("mrv") != int(landmark["mrv"]):
            raise ValueError(
                f"trims.mrv group {landmark['group']} mrv disagrees with its landmark"
            )
    if spinal_constraint.get("cap") != spinal_trim.get("cap") or spinal_constraint.get(
        "set_factors"
    ) != spinal_trim.get("set_factors") or spinal_constraint.get(
        "intensity_factors"
    ) != spinal_trim.get("intensity_factors"):
        raise ValueError("constraints/trims spinal cap and factors must agree")

    history = prepared.get("history") or {}
    frame: list[dict[str, Any]] = []
    for row in history.get("continuity_sets") or []:
        if not isinstance(row, Mapping):
            raise ValueError("history continuity_sets must be objects")
        if row.get("is_working_set") is not True:
            raise ValueError("history continuity_sets must hold working sets only")
        set_date = _parse_iso_date(row.get("date"))
        if set_date is None or len(str(row.get("date"))) != 10:
            raise ValueError("history continuity set date is malformed")
        frame.append({"date": set_date, "row": row})

    def ledger_group(exercise_id: str) -> str | None:
        entry = projection.get(exercise_id)
        if entry is None or entry["pattern"] is None or entry["pattern"] == "":
            return None
        if entry["key"] is None:
            raise ValueError(
                f"exercise {exercise_id} pattern {entry['pattern']!r} is not "
                "registered in pattern_volume_keys"
            )
        return str(entry["key"])

    monday = day - dt.timedelta(days=day.weekday())
    sunday = monday + dt.timedelta(days=6)

    # Weekly ledger constraint.
    done: dict[str, float] = {key: 0.0 for key in keys}
    budget_effective = budget_policy.get("set_accounting") == "effective"
    for item in frame:
        if not monday <= item["date"] <= day:
            continue
        group = ledger_group(str(item["row"].get("exercise_id") or ""))
        if group is None or group not in done:
            continue
        done[group] += 1.0
        if budget_effective:
            for target, weight in budget_indirect.get(group, []):
                if target in done:
                    done[target] += weight
    exempt: dict[str, float] = {key: 0.0 for key in keys}
    for effective, pattern, sets in exemptions:
        if monday <= effective <= sunday and pattern in exempt:
            exempt[pattern] += float(sets)
    chosen_targets = weekly_target_effective if budget_effective else weekly_target
    effective_targets = [
        (group, max(0.0, sets - exempt[group])) for group, sets in chosen_targets
    ]
    target_by_group = dict(effective_targets)
    for group in constraint_groups:
        name = str(group["group"])
        group["target_sets"] = round(target_by_group[name], 1)
        group["done_sets"] = float(int(done[name]))
    total_target = sum(sets for _group, sets in effective_targets)
    tolerance = finite(volume_constraint.get("tolerance")) or 0.0
    half_width = max(0.0, tolerance * total_target)
    volume_constraint["band_low_total_sets"] = total_target - half_width
    volume_constraint["band_high_total_sets"] = total_target + half_width

    # Under-MEV judgements.
    if not under_mev.get("enabled"):
        under_mev["groups"] = []
    else:
        window_start = monday - dt.timedelta(weeks=under_weeks - 1)
        observed: set[int] = set()
        direct: dict[str, float] = {}
        for item in frame:
            if not window_start <= item["date"] < day:
                continue
            exercise_id = str(item["row"].get("exercise_id") or "")
            entry = projection.get(exercise_id)
            if entry is None or entry["pattern"] is None:
                continue
            observed.add(item["date"].isocalendar()[1])
            if entry["pattern"] == "":
                group = ""
            else:
                group = ledger_group(exercise_id)
                if group is None:
                    continue
            direct[group] = direct.get(group, 0.0) + 1.0
        if not observed:
            under_mev["groups"] = []
        else:
            totals = dict(direct)
            if ledger_policy.get("set_accounting") == "effective":
                for group, sets in direct.items():
                    for target, weight in volume_indirect.get(group, []):
                        if target in landmark_by_group:
                            totals[target] = totals.get(target, 0.0) + sets * weight
            if coverage == "complete":
                labels = {
                    (window_start + dt.timedelta(weeks=offset)).isocalendar()[1]
                    for offset in range(under_weeks)
                }
            else:
                labels = set(observed)
            reset: set[int] = set()
            for row in active_breaks:
                begins = max(window_start, row["starts"])
                finish = min(day, row["ends"])
                if finish < begins:
                    continue
                cursor = begins - dt.timedelta(days=begins.weekday())
                while cursor <= finish:
                    reset.add(cursor.isocalendar()[1])
                    cursor += dt.timedelta(days=7)
            training_weeks = len((observed - reset) & labels)
            denominator = max(1, len(labels))

            # Injury-blocked groups: active regions in configured
            # order, direct links only, first region naming a
            # managed key wins.
            active_regions = {
                str(name)
                for name in (
                    (prepared.get("settings") or {}).get("injury_preference") or {}
                ).get("active_regions")
                or []
            }
            blocked: dict[str, str] = {}
            safety = prepared.get("safety") or {}
            for region in safety.get("injury_regions") or []:
                name = str(region.get("region") or "")
                if name not in active_regions:
                    continue
                direct_link = region.get("direct") or {}
                link_exercises = {str(e) for e in direct_link.get("exercises") or []}
                link_patterns = {str(p) for p in direct_link.get("patterns") or []}
                link_muscles = {str(m) for m in direct_link.get("muscles") or []}
                link_flags = {str(f) for f in direct_link.get("flags") or []}
                covered_patterns: set[str] = set()
                for exercise_id, entry in projection.items():
                    if not (
                        exercise_id in link_exercises
                        or (entry["pattern"] and entry["pattern"] in link_patterns)
                        or link_muscles.intersection(entry["muscles"])
                        or link_flags.intersection(entry["flags"])
                    ):
                        continue
                    if entry["pattern"]:
                        covered_patterns.add(str(entry["pattern"]))
                    group = ledger_group(exercise_id)
                    if group is not None and group in managed and group not in blocked:
                        blocked[group] = name
                for pattern in link_patterns:
                    if not pattern or pattern in covered_patterns:
                        continue
                    if pattern == "unknown":
                        group = "unknown"
                    elif pattern in pattern_keys:
                        group = pattern_keys[pattern]
                    else:
                        raise ValueError(
                            f"injury direct pattern {pattern!r} is not registered "
                            "in pattern_volume_keys"
                        )
                    if group in managed and group not in blocked:
                        blocked[group] = name

            groups: list[dict[str, Any]] = []
            for group in sorted(totals):
                average = totals[group] / denominator
                landmark = landmark_by_group.get(group)
                if landmark is None:
                    status, mev = "untargeted", 0.0
                elif training_weeks < len(labels):
                    status, mev = "insufficient_training", landmark["mev"]
                elif average < landmark["mev"]:
                    status, mev = "under", landmark["mev"]
                elif average > landmark["mrv"]:
                    status, mev = "over", landmark["mev"]
                elif average > landmark["mav_high"]:
                    status, mev = "high", landmark["mev"]
                else:
                    status, mev = "within", landmark["mev"]
                groups.append(
                    {
                        "group": group,
                        "mev": mev,
                        "average_sets": round(average, 2),
                        "weeks": under_weeks,
                        "status": status,
                        "blocked_region": blocked.get(group),
                    }
                )
            under_mev["groups"] = groups

    # Acute:chronic exposure.
    acute_start = day - dt.timedelta(days=acute_days - 1)
    chronic_end = acute_start - dt.timedelta(days=1)
    chronic_start = chronic_end - dt.timedelta(days=chronic_days - 1)
    load_start = chronic_start - dt.timedelta(days=7)
    acute_hard = 0
    chronic_hard = 0
    chronic_sets = 0
    chronic_rated = 0
    chronic_sessions: set[str] = set()
    chronic_dates: set[dt.date] = set()
    frame_any = False
    group_counts: dict[str, list[int]] = {}
    for item in frame:
        if not load_start <= item["date"] <= day:
            continue
        frame_any = True
        row = item["row"]
        group = ledger_group(str(row.get("exercise_id") or "")) or "unknown"
        counts = group_counts.setdefault(group, [0, 0])
        rir = finite(row.get("rir"))
        hard = rir is not None and rir <= effort_max_rir
        if item["date"] >= acute_start:
            if hard:
                acute_hard += 1
                counts[0] += 1
        elif item["date"] >= chronic_start:
            chronic_sets += 1
            if rir is not None:
                chronic_rated += 1
            chronic_sessions.add(str(row.get("session_id") or ""))
            chronic_dates.add(item["date"])
            if hard:
                chronic_hard += 1
                counts[1] += 1
    if not frame_any:
        gap = 0
    else:
        points = [chronic_start, *sorted(chronic_dates), chronic_end]
        gap = max(
            (later - earlier).days
            for earlier, later in zip(points, points[1:], strict=False)
        )
    ratio_weeks = chronic_days / 7.0
    ratio = (
        acute_hard / (chronic_hard / ratio_weeks)
        if chronic_hard > 0 and ratio_weeks > 0
        else None
    )
    abstain: list[str] = []
    if any(
        row["starts"] <= day and row["ends"] >= chronic_start
        for row in active_breaks
    ):
        abstain.append("break_in_window")
    if any(chronic_start <= applied <= day for applied in deload_dates):
        abstain.append("deload_in_window")
    if len(chronic_sessions) < min_sessions:
        abstain.append("insufficient_sessions")
    coverage_fraction = chronic_rated / chronic_sets if chronic_sets else 0.0
    if coverage_fraction < min_coverage:
        abstain.append("low_coverage")
    if chronic_hard <= 0:
        abstain.append("zero_baseline")
    if gap > gap_days:
        abstain.append("gap_in_window")

    def signal_for(value: float | None) -> str:
        if value is None:
            return "unknown"
        if value >= high_ratio:
            return "high"
        if value <= low_ratio:
            return "low"
        return "normal"

    exposure_trim["signal"] = "unknown" if abstain else signal_for(ratio)
    exposure_trim["ratio"] = ratio
    exposure_trim["abstain"] = abstain
    exposure_groups: list[dict[str, Any]] = []
    for group in sorted(group_counts):
        group_acute, group_chronic = group_counts[group]
        group_ratio = (
            group_acute / (group_chronic / ratio_weeks)
            if group_chronic > 0 and ratio_weeks > 0
            else None
        )
        baseline = group_chronic / ratio_weeks if group_chronic else 0.0
        exposure_groups.append(
            {
                "group": group,
                "acute_hard_sets": group_acute,
                "chronic_hard_sets": group_chronic,
                "baseline": round(baseline, 2),
                "ratio": None if group_ratio is None else round(group_ratio, 2),
                "signal": signal_for(group_ratio),
            }
        )
    exposure_trim["groups"] = exposure_groups

    # MRV prior sets (strictly inside the trailing week).
    prior_counts: dict[str, int] = {}
    for item in frame:
        if not day - dt.timedelta(days=7) < item["date"] < day:
            continue
        group = ledger_group(str(item["row"].get("exercise_id") or ""))
        if group is not None:
            prior_counts[group] = prior_counts.get(group, 0) + 1
    for group in mrv_groups:
        group["prior_sets"] = prior_counts.get(str(group["group"]), 0)

    # Spinal week cost: one exposure per (session, exercise).
    e1rm_policy = history.get("e1rm_policy") or {}
    max_reliable = finite(e1rm_policy.get("max_reliable_reps")) or 0.0
    max_usable = finite(e1rm_policy.get("max_usable_reps")) or 0.0
    applicable = history.get("e1rm_applicable") or {}
    grouped: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for item in frame:
        if not monday <= item["date"] < day:
            continue
        row = item["row"]
        grouped.setdefault(
            (str(row.get("session_id") or ""), str(row.get("exercise_id") or "")),
            [],
        ).append(row)

    def band_factor(value: float | None, bands: Any) -> float:
        if value is None:
            return 1.0
        for band in bands or []:
            if value <= float(band["max"]):
                return float(band["factor"])
        return 1.0

    prior_cost = 0.0
    prior_mix: dict[str, int] = {}
    for (_session_id, exercise_id), rows in sorted(grouped.items()):
        entry = projection.get(exercise_id)
        if entry is None or not entry["high_fatigue"]:
            continue
        if entry["pattern"] in excluded:
            continue
        base = spinal_costs.get(exercise_id, entry["spinal_cost"])
        if base is None:
            continue
        intensities: list[float] = []
        poisoned = False
        for row in rows:
            load = _num(row.get("load_kg"))
            if load is not None and load == 0.0:
                continue
            estimate = _set_e1rm(
                row, bool(applicable.get(exercise_id)), max_reliable, max_usable
            )
            if estimate is None or load is None or estimate[0] == 0.0:
                poisoned = True
            else:
                intensities.append(load / estimate[0])
        intensity = (
            None
            if poisoned or not intensities
            else sum(intensities) / len(intensities)
        )
        prior_cost += (
            base
            * band_factor(float(len(rows)), spinal_trim.get("set_factors"))
            * band_factor(intensity, spinal_trim.get("intensity_factors"))
        )
        prior_mix[exercise_id] = prior_mix.get(exercise_id, 0) + 1
    iso_year, iso_week, _iso_day = day.isocalendar()
    spinal_trim["week"] = f"{iso_year:04d}-W{iso_week:02d}"
    spinal_trim["prior_cost"] = prior_cost
    spinal_trim["prior_mix"] = [
        {"exercise_id": exercise_id, "exposures": prior_mix[exercise_id]}
        for exercise_id in sorted(prior_mix)
    ]
    spinal_constraint["spent"] = prior_cost


def _prepare_deload(prepared: dict[str, Any]) -> None:
    """Re-derive the v23 deload decision/suggestion/evaluation.

    Independent restatement of the core deload derivation (issue
    #98 PR 5): the due scheduled occurrence from the raw
    break/postponement rows and the block anchor, the acceptance
    overlay and deferral presentability from the decision ledger
    rows, the spinal consecutive-week trigger and the local
    regional trigger from continuity sets and symptom rows, and
    the presentation composition. Supplied derived fields are
    malformed (they are not on the wire); malformed policy or raw
    rows raise, exactly as a document the core would reject.
    Policy values are read from the document, never from a
    compiled copy. The derived facts land in
    ``deload.derived`` (and ``deload.applied`` for the reduction
    restatement); the diagnostics gate judges the core's
    structured outcomes against them.
    """
    deload = prepared.get("deload")
    if not isinstance(deload, dict):
        raise ValueError("input deload must be an object")
    for field in ("applied", "suggestion", "derived"):
        if field in deload:
            raise ValueError(
                f"deload.{field} is core-derived and must not be supplied"
            )
    config = deload.get("config")
    policy = deload.get("policy")
    schedule = deload.get("schedule")
    if not isinstance(config, Mapping) or not isinstance(policy, Mapping) \
            or not isinstance(schedule, Mapping):
        raise ValueError("deload config/policy/schedule must be objects")
    session_raw = (prepared.get("session") or {}).get("date")
    session = _parse_iso_date(session_raw)
    if session is None or len(str(session_raw)) != 10:
        raise ValueError("session.date is not an ISO date")

    def positive_int(value: Any, where: str) -> int:
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise ValueError(f"{where} must be a positive integer")
        return value

    def boolean(value: Any, where: str) -> bool:
        if not isinstance(value, bool):
            raise ValueError(f"{where} must be a boolean")
        return value

    def exact_date(value: Any, where: str) -> dt.date:
        parsed = _parse_iso_date(value)
        if parsed is None or len(str(value)) != 10:
            raise ValueError(f"deload {where} date {value!r} is not YYYY-MM-DD")
        return parsed

    scheduled_policy = policy.get("scheduled")
    reactive_policy = policy.get("reactive")
    if not isinstance(scheduled_policy, Mapping) \
            or not isinstance(reactive_policy, Mapping):
        raise ValueError("deload policy scheduled/reactive must be objects")
    local_policy = reactive_policy.get("local")
    if not isinstance(local_policy, Mapping):
        raise ValueError("deload policy reactive.local must be an object")
    enabled = boolean(policy.get("enabled"), "deload policy enabled")
    scheduled_enabled = boolean(
        scheduled_policy.get("enabled"), "deload policy scheduled.enabled"
    )
    every_weeks = positive_int(
        scheduled_policy.get("every_weeks"),
        "deload policy scheduled.every_weeks",
    )
    reactive_enabled = boolean(
        reactive_policy.get("enabled"), "deload policy reactive.enabled"
    )
    consecutive_weeks = positive_int(
        reactive_policy.get("consecutive_weeks"),
        "deload policy reactive.consecutive_weeks",
    )
    consecutive_flares = positive_int(
        reactive_policy.get("consecutive_flares"),
        "deload policy reactive.consecutive_flares",
    )
    local_enabled = boolean(
        local_policy.get("enabled"), "deload policy reactive.local.enabled"
    )
    local_scope = local_policy.get("scope")
    if local_scope not in ("attributed", "mapped"):
        raise ValueError("deload policy reactive.local.scope is malformed")
    lookback_days = positive_int(
        local_policy.get("lookback_days"),
        "deload policy reactive.local.lookback_days",
    )
    scope_confidences = local_policy.get("scope_confidences")
    if not isinstance(scope_confidences, list) or not scope_confidences \
            or any(
                value not in ("possible", "likely", "strong")
                for value in scope_confidences
            ) \
            or len(set(scope_confidences)) != len(scope_confidences):
        raise ValueError(
            "deload policy reactive.local.scope_confidences must be a "
            "non-empty distinct list from the stored vocabulary"
        )
    positive_int(config.get("minimum_sets"), "deload config minimum_sets")
    multiplier = _num(config.get("load_multiplier"))
    if multiplier is None or not math.isfinite(multiplier) \
            or multiplier <= 0.0 or multiplier > 1.0:
        raise ValueError("deload config load_multiplier must be in (0, 1]")

    safety = prepared.get("safety") or {}
    weights = safety.get("load_weights")
    if not isinstance(weights, Mapping):
        raise ValueError("safety load_weights must be an object")
    weight_direct = positive_int(weights.get("direct"), "safety load_weights direct")
    weight_indirect = positive_int(
        weights.get("indirect"), "safety load_weights indirect"
    )
    regions = safety.get("injury_regions") or []
    if not isinstance(regions, list) or any(
        not isinstance(region, Mapping) for region in regions
    ):
        raise ValueError("safety injury_regions must be a list of objects")
    for region in regions:
        positive_int(
            region.get("min_session_load"),
            f"safety injury region {region.get('region')!r} min_session_load",
        )
    symptom_rows = safety.get("symptom_rows") or []
    for row in symptom_rows:
        confidence = row.get("attribution_confidence")
        if confidence is not None and confidence not in (
            "possible", "likely", "strong"
        ):
            raise ValueError(
                f"safety symptom row {row.get('log_id')} "
                f"attribution_confidence {confidence!r} is outside the "
                "stored vocabulary"
            )

    presentation = schedule.get("presentation")
    if presentation not in (
        "none", "issuance", "preview", "forecast",
        "cli_confirmed", "cli_unconfirmed",
    ):
        raise ValueError("deload schedule presentation is malformed")
    breaks = schedule.get("breaks") or []
    postponements = schedule.get("postponements") or []
    decisions = schedule.get("decisions") or []
    for name, rows in (
        ("breaks", breaks), ("postponements", postponements),
        ("decisions", decisions),
    ):
        if not isinstance(rows, list) or any(
            not isinstance(row, Mapping) for row in rows
        ):
            raise ValueError(f"deload schedule {name} must be a list of objects")
    seen: set[Any] = set()
    for row in breaks:
        if row.get("break_id") in seen:
            raise ValueError(
                f"deload schedule duplicate break_id {row.get('break_id')}"
            )
        seen.add(row.get("break_id"))
        starts = exact_date(row.get("starts_on"), "break starts_on")
        ends = exact_date(row.get("ends_on"), "break ends_on")
        if ends < starts:
            raise ValueError(
                f"deload schedule break {row.get('break_id')} ends before "
                "it starts"
            )
    seen = set()
    for row in postponements:
        if row.get("postponement_id") in seen:
            raise ValueError(
                "deload schedule duplicate postponement_id "
                f"{row.get('postponement_id')}"
            )
        seen.add(row.get("postponement_id"))
        exact_date(row.get("recorded_on"), "postponement recorded_on")
        exact_date(row.get("postponed_until"), "postponement postponed_until")
    seen = set()
    for row in decisions:
        if row.get("decision_id") in seen:
            raise ValueError(
                f"deload schedule duplicate decision_id {row.get('decision_id')}"
            )
        seen.add(row.get("decision_id"))
        if not row.get("event_id"):
            raise ValueError("deload schedule decision event_id is empty")
        if row.get("decision") not in ("accepted", "deferred", "dismissed"):
            raise ValueError("deload schedule decision is malformed")
        exact_date(row.get("schedule_anchor"), "decision schedule_anchor")
        exact_date(row.get("window_starts_on"), "decision window_starts_on")
        exact_date(row.get("window_ends_on"), "decision window_ends_on")
        exact_date(str(row.get("decided_at"))[:10], "decision decided_at")

    frozen = deload.get("frozen_decision")
    if frozen is not None:
        if not isinstance(frozen, dict):
            raise ValueError("deload frozen_decision must be an object")
        if presentation != "none":
            raise ValueError(
                "deload.frozen_decision requires schedule.presentation none"
            )
    if presentation == "none" or not enabled:
        deload["derived"] = {
            "applied": frozen,
            "suggestion": None,
            "evaluation": {
                "status": "not_evaluated" if enabled else "disabled",
                "trigger": None,
                "failures": [],
                "spinal": None,
                "local": None,
                "scheduled": None,
            },
        }
        deload["applied"] = frozen
        return

    # --- scheduled occurrence ---
    calendar = prepared.get("calendar") or {}
    anchor_raw = calendar.get("block_start_date")
    occurrence: dict[str, Any] | None = None
    schedule_status = "not_due"
    if not scheduled_enabled:
        schedule_status = "disabled"
    elif not anchor_raw or _parse_iso_date(anchor_raw) is None:
        schedule_status = "no_anchor"
    else:
        anchor = _parse_iso_date(anchor_raw)
        assert anchor is not None
        if session >= anchor:
            cancelled = {
                row.get("cancels_break_id")
                for row in breaks
                if row.get("cancels_break_id") is not None
            }
            active = [
                row for row in breaks
                if row.get("cancels_break_id") is None
                and row.get("break_id") not in cancelled
            ]
            covering = any(
                exact_date(row.get("starts_on"), "break starts_on")
                <= session
                <= exact_date(row.get("ends_on"), "break ends_on")
                for row in active
            )
            if covering:
                schedule_status = "suppressed_break"
            else:
                latest_end: dt.date | None = None
                for row in active:
                    end = exact_date(row.get("ends_on"), "break ends_on")
                    if anchor <= end <= session and (
                        latest_end is None or end > latest_end
                    ):
                        latest_end = end
                if latest_end is not None:
                    anchor = latest_end + dt.timedelta(days=1)
                eligible = [
                    row for row in postponements
                    if exact_date(row.get("recorded_on"), "postponement")
                    <= session
                ]
                postponed_until: dt.date | None = None
                if eligible:
                    latest_postponement = max(
                        eligible,
                        key=lambda row: (
                            str(row.get("recorded_on")),
                            int(row.get("postponement_id") or 0),
                        ),
                    )
                    recorded = exact_date(
                        latest_postponement.get("recorded_on"), "postponement"
                    )
                    if latest_end is None or recorded > latest_end:
                        postponed_until = exact_date(
                            latest_postponement.get("postponed_until"),
                            "postponement",
                        )
                        anchor = postponed_until - dt.timedelta(
                            weeks=every_weeks - 1
                        )
                week = (session - anchor).days // 7 + 1
                if week >= 1:
                    count = week // every_weeks
                    if count >= 1:
                        window_start = anchor + dt.timedelta(
                            weeks=count * every_weeks - 1
                        )
                        window_end = window_start + dt.timedelta(days=6)
                        occurrence = {
                            "event_id": (
                                f"scheduled:{anchor.isoformat()}:"
                                f"{window_start.isoformat()}"
                            ),
                            "anchor": anchor,
                            "window_start": window_start,
                            "window_end": window_end,
                            "block_week": count * every_weeks,
                            "due": window_start <= session <= window_end,
                            "postponed_until": postponed_until,
                        }
                        schedule_status = "due" if occurrence["due"] else "not_due"

    include_deferred = presentation in ("issuance", "preview")
    pending_deferral = None
    if include_deferred and occurrence is not None:
        not_before = occurrence["window_start"].isoformat()
        candidates = [
            row for row in decisions
            if row.get("decision") == "deferred"
            and str(row.get("window_starts_on")) >= not_before
            and not any(
                later.get("event_id") == row.get("event_id")
                and int(later.get("decision_id") or 0)
                > int(row.get("decision_id") or 0)
                for later in decisions
            )
        ]
        if candidates:
            pending_deferral = max(
                candidates, key=lambda row: int(row.get("decision_id") or 0)
            )
    due = occurrence if occurrence is not None and occurrence["due"] else None
    scheduled_event: dict[str, Any] | None = None
    if pending_deferral is not None and due is None:
        evidence = {
            "kind": "scheduled",
            "event_id": pending_deferral.get("event_id"),
            "schedule_anchor": pending_deferral.get("schedule_anchor"),
            "window_starts_on": pending_deferral.get("window_starts_on"),
            "window_ends_on": pending_deferral.get("window_ends_on"),
            "block_week": None,
            "every_weeks": every_weeks,
            "postponed_until": None,
            "postponed_window_reached": False,
            "deferred_pending": True,
            "owner_decision": pending_deferral.get("decision"),
            "owner_decision_id": pending_deferral.get("decision_id"),
            "owner_decided_on": str(pending_deferral.get("decided_at"))[:10],
            "owner_reconsider_after": pending_deferral.get(
                "reconsider_after_issuance_id"
            ),
        }
        scheduled_event = {"evidence": evidence, "block_week": None}
        schedule_status = "deferred_pending"
    elif due is not None:
        stored_rows = [
            row for row in decisions if row.get("event_id") == due["event_id"]
        ]
        stored = (
            max(stored_rows, key=lambda row: int(row.get("decision_id") or 0))
            if stored_rows else None
        )
        evidence = {
            "kind": "scheduled",
            "event_id": due["event_id"],
            "schedule_anchor": due["anchor"].isoformat(),
            "window_starts_on": due["window_start"].isoformat(),
            "window_ends_on": due["window_end"].isoformat(),
            "block_week": due["block_week"],
            "every_weeks": every_weeks,
            "postponed_until": (
                due["postponed_until"].isoformat()
                if due["postponed_until"] is not None else None
            ),
            "postponed_window_reached": bool(
                due["postponed_until"] is not None
                and session >= due["postponed_until"]
            ),
            "deferred_pending": False,
            "owner_decision": stored.get("decision") if stored else None,
            "owner_decision_id": stored.get("decision_id") if stored else None,
            "owner_decided_on": (
                str(stored.get("decided_at"))[:10] if stored else None
            ),
            "owner_reconsider_after": (
                stored.get("reconsider_after_issuance_id") if stored else None
            ),
        }
        scheduled_event = {"evidence": evidence, "block_week": due["block_week"]}
    if scheduled_event is not None:
        pending_decision = schedule.get("pending_owner_decision")
        pending_event = schedule.get("pending_event_id")
        if pending_decision is not None and pending_event is not None \
                and pending_event == scheduled_event["evidence"]["event_id"]:
            if pending_decision not in ("accepted", "deferred", "dismissed"):
                raise ValueError("deload pending owner decision is malformed")
            scheduled_event["evidence"]["owner_decision"] = pending_decision
        scheduled_eval: dict[str, Any] = {
            "status": schedule_status,
            "event_id": scheduled_event["evidence"]["event_id"],
            "schedule_anchor": scheduled_event["evidence"]["schedule_anchor"],
            "window_starts_on": scheduled_event["evidence"]["window_starts_on"],
            "window_ends_on": scheduled_event["evidence"]["window_ends_on"],
            "block_week": scheduled_event["block_week"],
            "owner_decision": scheduled_event["evidence"]["owner_decision"],
        }
    elif occurrence is not None:
        scheduled_eval = {
            "status": schedule_status,
            "event_id": occurrence["event_id"],
            "schedule_anchor": occurrence["anchor"].isoformat(),
            "window_starts_on": occurrence["window_start"].isoformat(),
            "window_ends_on": occurrence["window_end"].isoformat(),
            "block_week": occurrence["block_week"],
            "owner_decision": None,
        }
    else:
        scheduled_eval = {
            "status": schedule_status,
            "event_id": None,
            "schedule_anchor": None,
            "window_starts_on": None,
            "window_ends_on": None,
            "block_week": None,
            "owner_decision": None,
        }

    def deferral_reconsiderable() -> bool:
        if scheduled_event is None:
            return False
        evidence = scheduled_event["evidence"]
        if evidence["owner_decision"] != "deferred":
            return False
        issuance = schedule.get("issuance_id")
        if issuance is None:
            return False
        covered = evidence["owner_reconsider_after"]
        if covered == "unissued":
            return False
        return issuance != covered

    def simple_block_week() -> int | None:
        anchor = _parse_iso_date(anchor_raw) if anchor_raw else None
        if anchor is None or session < anchor:
            return None
        return (session - anchor).days // 7 + 1

    # --- reactive spinal ---
    history = prepared.get("history") or {}
    continuity_sets = history.get("continuity_sets") or []
    volume = prepared.get("volume") or {}
    projection = volume.get("exercise_projection") or {}
    spinal_policy = ((volume.get("policy") or {}).get("spinal")) or {}
    spinal_costs = spinal_policy.get("costs") or {}
    excluded_patterns = set(spinal_policy.get("excluded_patterns") or [])
    spinal_constraint = (prepared.get("constraints") or {}).get("spinal") or {}

    def band_factor(value: float | None, bands: Any) -> float:
        if value is None:
            return 1.0
        for band in bands or []:
            if value <= float(band["max"]):
                return float(band["factor"])
        return 1.0

    def spinal_evaluation() -> dict[str, Any]:
        e1rm_policy = history.get("e1rm_policy") or {}
        max_reliable = _num(e1rm_policy.get("max_reliable_reps")) or 0.0
        max_usable = _num(e1rm_policy.get("max_usable_reps")) or 0.0
        applicable = history.get("e1rm_applicable") or {}
        groups: dict[tuple[str, dt.date, str, str], dict[str, Any]] = {}
        for row in continuity_sets:
            if row.get("is_working_set") is not True:
                continue
            day = _parse_iso_date(row.get("date"))
            if day is None or day > session:
                continue
            iso_year, iso_week, _iso_day = day.isocalendar()
            label = f"{iso_year:04d}-W{iso_week:02d}"
            monday = day - dt.timedelta(days=day.weekday())
            key = (
                label, monday,
                str(row.get("session_id") or ""),
                str(row.get("exercise_id") or ""),
            )
            group = groups.setdefault(
                key, {"sets": 0, "sum": 0.0, "count": 0, "poisoned": False}
            )
            group["sets"] += 1
            load = _num(row.get("load_kg"))
            if load is not None and load == 0.0:
                continue
            estimate = _set_e1rm(
                row, bool(applicable.get(key[3])), max_reliable, max_usable
            )
            if load is not None and estimate is not None and estimate[0] != 0.0:
                group["sum"] += load / estimate[0]
                group["count"] += 1
            else:
                group["poisoned"] = True
        per_week: dict[str, tuple[dt.date, float]] = {}
        uncostable: dict[str, tuple[dt.date, set[str]]] = {}
        for (label, monday, _session_id, exercise_id), group in groups.items():
            entry = projection.get(exercise_id)
            if entry is None:
                uncostable.setdefault(label, (monday, set()))[1].add(exercise_id)
                continue
            if not entry.get("high_fatigue_spinal"):
                continue
            if entry.get("pattern") in excluded_patterns:
                continue
            base = spinal_costs.get(exercise_id, entry.get("spinal_cost"))
            if base is None:
                uncostable.setdefault(label, (monday, set()))[1].add(exercise_id)
                continue
            intensity = (
                None
                if group["poisoned"] or group["count"] == 0
                else group["sum"] / group["count"]
            )
            factor = band_factor(
                float(group["sets"]), spinal_constraint.get("set_factors")
            ) * band_factor(
                intensity, spinal_constraint.get("intensity_factors")
            )
            prior_monday, prior_cost = per_week.get(label, (monday, 0.0))
            per_week[label] = (prior_monday, prior_cost + float(base) * factor)
        weeks = sorted(per_week)
        selected = weeks[-consecutive_weeks:] if weeks else []
        earliest = per_week[selected[0]][0] if selected else None
        failure_exercises = sorted({
            exercise_id
            for monday, ids in uncostable.values()
            if earliest is None or monday >= earliest
            for exercise_id in ids
        })
        gaps = (
            [
                (per_week[selected[index + 1]][0] - per_week[selected[index]][0]).days
                for index in range(len(selected) - 1)
            ]
            if len(selected) == consecutive_weeks else []
        )
        costs = {
            label: math.floor(per_week[label][1] * 100.0 + 0.5) / 100.0
            for label in selected
        }
        cap = float(spinal_constraint.get("cap") or 0.0)
        exercise_ids = sorted(
            exercise_id
            for exercise_id, entry in projection.items()
            if entry.get("high_fatigue_spinal")
        )
        activated = (
            len(selected) == consecutive_weeks
            and all(gap == 7 for gap in gaps)
            and all(cost > cap for cost in costs.values())
        )
        if failure_exercises and not activated:
            status, error_code = "failed", "spinal_cost_unavailable"
        elif activated:
            status, error_code = "activated", None
        else:
            status, error_code = "not_activated", None
        return {
            "status": status,
            "trigger": "spinal_overload",
            "required_weeks": consecutive_weeks,
            "available_weeks": len(weeks),
            "weeks": selected,
            "gaps_days": gaps,
            "cap": cap,
            "costs": costs,
            "exercise_ids": exercise_ids,
            "error_code": error_code,
            "failure_exercise_ids": failure_exercises,
        }

    # --- reactive local ---
    def link_matches(link: Mapping[str, Any], exercise_id: str) -> bool:
        if exercise_id in (link.get("exercises") or []):
            return True
        entry = projection.get(exercise_id) or {}
        pattern = entry.get("pattern")
        if pattern is None and exercise_id.startswith("pattern:"):
            pattern = exercise_id.removeprefix("pattern:")
        if pattern is not None and pattern in (link.get("patterns") or []):
            return True
        if set(link.get("muscles") or []) & set(entry.get("primary_muscles") or []):
            return True
        return bool(
            set(link.get("flags") or []) & set(entry.get("taxonomy_flags") or [])
        )

    def region_weight(region: Mapping[str, Any], exercise_id: str) -> int:
        if link_matches(region.get("direct") or {}, exercise_id):
            return weight_direct
        if link_matches(region.get("indirect") or {}, exercise_id):
            return weight_indirect
        return 0

    def linked_exercises(region: Mapping[str, Any]) -> list[str]:
        ids = {
            exercise_id
            for exercise_id in projection
            if region_weight(region, exercise_id) > 0
        }
        covered = {
            (projection.get(exercise_id) or {}).get("pattern")
            for exercise_id in ids
        }
        for link_name in ("direct", "indirect"):
            for pattern in (region.get(link_name) or {}).get("patterns") or []:
                if pattern not in covered:
                    ids.add(f"pattern:{pattern}")
        return sorted(ids)

    def local_evaluation() -> tuple[list[dict[str, Any]], dict[str, Any]]:
        if not reactive_enabled or not local_enabled:
            return [], {
                "status": "disabled",
                "regions": [],
                "scope": local_scope,
                "attribution_notes": [],
                "failures": [],
            }
        start = session - dt.timedelta(days=lookback_days)
        found: list[dict[str, Any]] = []
        for region in regions:
            if not region.get("deload_enabled"):
                continue
            region_name = region.get("region")
            region_rows = [
                row for row in symptom_rows
                if row.get("region") == region_name
                and (_parse_iso_date(row.get("logged_on")) or session) <= session
                and _parse_iso_date(row.get("logged_on")) is not None
            ]
            if not region_rows:
                continue
            latest = max(
                region_rows,
                key=lambda row: (str(row.get("logged_on")), int(row.get("log_id") or 0)),
            )
            if int(latest.get("level") or 0) == 0:
                continue
            load_by_date: dict[dt.date, int] = {}
            for row in continuity_sets:
                if row.get("is_working_set") is not True:
                    continue
                day = _parse_iso_date(row.get("date"))
                if day is None or day < start or day > session:
                    continue
                weight = region_weight(region, str(row.get("exercise_id") or ""))
                if weight > 0:
                    load_by_date[day] = load_by_date.get(day, 0) + weight
            loaded = sorted(
                day for day, load in load_by_date.items()
                if load >= int(region.get("min_session_load") or 0)
            )
            run: list[dict[str, Any]] = []
            for day in reversed(loaded):
                same_day = [
                    row for row in symptom_rows
                    if row.get("region") == region_name
                    and _parse_iso_date(row.get("logged_on")) == day
                ]
                if same_day:
                    entry = max(
                        same_day, key=lambda row: int(row.get("log_id") or 0)
                    )
                else:
                    next_day = [
                        row for row in symptom_rows
                        if row.get("region") == region_name
                        and row.get("timing") == "next_morning"
                        and _parse_iso_date(row.get("logged_on"))
                        == day + dt.timedelta(days=1)
                    ]
                    if not next_day:
                        continue
                    entry = max(
                        next_day, key=lambda row: int(row.get("log_id") or 0)
                    )
                if int(entry.get("level") or 0) == 0:
                    break
                run.append({
                    "exposure_on": day.isoformat(),
                    "level": int(entry.get("level") or 0),
                    "observed_on": entry.get("logged_on"),
                    "timing": entry.get("timing"),
                    "attributed_session_id": entry.get("attributed_session_id"),
                    "attributed_exercise_id": entry.get("attributed_exercise_id"),
                    "attribution_confidence": entry.get("attribution_confidence"),
                })
                if len(run) >= consecutive_flares:
                    break
            if len(run) < consecutive_flares:
                continue
            latest_day = _parse_iso_date(latest.get("logged_on"))
            assert latest_day is not None
            age = (session - latest_day).days
            stale = age > int(region.get("max_entry_age_days") or 0)
            linked = linked_exercises(region)
            # Attribution narrowing.
            scope_source = "mapped"
            attribution: list[dict[str, Any]] = []
            notes: list[dict[str, Any]] = []
            supplied = [
                item for item in run
                if item["attributed_session_id"] is not None
            ]
            if local_scope == "attributed" and supplied:
                def note(item: dict[str, Any], reason: str) -> dict[str, Any]:
                    return {"exposure_on": item["exposure_on"], "reason": reason}

                if not region.get("attribution_scope_enabled"):
                    notes = [
                        note(item, "attribution_scope_disabled")
                        for item in supplied
                    ]
                elif stale:
                    notes = [note(item, "stale_evidence") for item in supplied]
                else:
                    usable: list[dict[str, Any]] = []
                    for item in supplied:
                        exercise_id = item["attributed_exercise_id"]
                        if exercise_id is None:
                            notes.append(note(item, "session_only"))
                            continue
                        confidence = item["attribution_confidence"]
                        if confidence not in scope_confidences:
                            row = note(item, "low_confidence")
                            if confidence is not None:
                                row["confidence"] = confidence
                            notes.append(row)
                            continue
                        if exercise_id not in linked:
                            row = note(item, "not_in_region_map")
                            row["exercise_id"] = exercise_id
                            notes.append(row)
                            continue
                        usable.append({
                            "exercise_id": exercise_id,
                            "label": (
                                (projection.get(exercise_id) or {}).get("label")
                                or exercise_id
                            ),
                            "confidence": confidence,
                            "exposure_on": item["exposure_on"],
                            "region": region_name,
                        })
                    if usable:
                        unique: dict[str, dict[str, Any]] = {}
                        for row in usable:
                            unique.setdefault(row["exercise_id"], row)
                        attribution = [unique[key] for key in sorted(unique)]
                        scope_source = "attributed"
            exercise_ids = (
                sorted({row["exercise_id"] for row in attribution})
                if scope_source == "attributed" else linked
            )
            patterns = sorted({
                pattern
                for link_name in ("direct", "indirect")
                for pattern in (region.get(link_name) or {}).get("patterns") or []
            })
            found.append({
                "region": region_name,
                "label": region.get("label"),
                "exposures": [
                    {
                        "exposure_on": item["exposure_on"],
                        "level": item["level"],
                        "observed_on": item["observed_on"],
                        "timing": item["timing"],
                    }
                    for item in run
                ],
                "latest": {
                    "level": int(latest.get("level") or 0),
                    "on": latest.get("logged_on"),
                    "timing": latest.get("timing"),
                    "age_days": age,
                },
                "exercise_ids": exercise_ids,
                "patterns": patterns,
                "scope_source": scope_source,
                "attribution": attribution,
                "attribution_notes": notes,
                "stale": stale,
            })
        evaluation = {
            "status": "activated" if found else "not_activated",
            "regions": [item["region"] for item in found],
            "scope": local_scope,
            "attribution_notes": [
                note for item in found for note in item["attribution_notes"]
            ],
            "failures": [],
        }
        return found, evaluation

    spinal_eval: dict[str, Any] | None = None
    reactive: dict[str, Any] | None = None
    failures: list[dict[str, Any]] = []
    if reactive_enabled:
        spinal_eval = spinal_evaluation()
        if spinal_eval["status"] == "activated":
            reactive = {
                "trigger": "reactive",
                "block_week": simple_block_week(),
                "scope": "spinal_cost",
                "scope_source": "spinal",
                "attribution": [],
                "regions": [],
                "patterns": [],
                "exercise_ids": spinal_eval["exercise_ids"],
                "evidence": {
                    "kind": "spinal",
                    "required_weeks": spinal_eval["required_weeks"],
                    "available_weeks": spinal_eval["available_weeks"],
                    "weeks": spinal_eval["weeks"],
                    "gaps_days": spinal_eval["gaps_days"],
                    "cap": spinal_eval["cap"],
                    "costs": spinal_eval["costs"],
                    "exercise_ids": spinal_eval["exercise_ids"],
                },
                "policy": "reactive.spinal.v1",
                "event_id": None,
                "schedule_anchor": None,
                "window_starts_on": None,
                "window_ends_on": None,
                "owner_decision": None,
                "owner_decision_id": None,
                "owner_decided_on": None,
                "owner_reconsider_after": None,
            }
            local_eval: dict[str, Any] = {
                "status": "not_evaluated",
                "regions": [],
                "scope": local_scope,
                "attribution_notes": [],
                "failures": [],
            }
        else:
            if spinal_eval["status"] == "failed":
                failures = [{
                    "trigger": "spinal_overload",
                    "error_code": spinal_eval["error_code"]
                    or "spinal_cost_unavailable",
                    "exercise_ids": spinal_eval["failure_exercise_ids"],
                    "detail": None,
                }]
            found, local_eval = local_evaluation()
            if found:
                sources = {item["scope_source"] for item in found}
                if sources == {"attributed"}:
                    scope_source = "attributed"
                elif "attributed" in sources:
                    scope_source = "mixed"
                else:
                    scope_source = "mapped"
                attribution = sorted(
                    (
                        row
                        for item in found
                        for row in item["attribution"]
                    ),
                    key=lambda row: (row["region"], row["exercise_id"]),
                )
                reactive = {
                    "trigger": "reactive_local",
                    "block_week": simple_block_week(),
                    "scope": "local",
                    "scope_source": scope_source,
                    "attribution": attribution,
                    "regions": [item["region"] for item in found],
                    "patterns": sorted({
                        pattern
                        for item in found
                        for pattern in item["patterns"]
                    }),
                    "exercise_ids": sorted({
                        exercise_id
                        for item in found
                        for exercise_id in item["exercise_ids"]
                    }),
                    "evidence": {"kind": "local", "regions": found},
                    "policy": "reactive.local.v1",
                    "event_id": None,
                    "schedule_anchor": None,
                    "window_starts_on": None,
                    "window_ends_on": None,
                    "owner_decision": None,
                    "owner_decision_id": None,
                    "owner_decided_on": None,
                    "owner_reconsider_after": None,
                }
    else:
        _found, local_eval = local_evaluation()

    if not reactive_enabled:
        status = "disabled"
    elif spinal_eval is not None and spinal_eval["status"] == "activated":
        status = "activated"
    elif spinal_eval is not None and spinal_eval["status"] == "failed":
        status = "failed"
    else:
        status = "not_activated"

    def scheduled_decision() -> dict[str, Any]:
        assert scheduled_event is not None
        evidence = scheduled_event["evidence"]
        return {
            "trigger": "scheduled",
            "block_week": scheduled_event["block_week"],
            "scope": "full",
            "scope_source": "mapped",
            "attribution": [],
            "regions": [],
            "patterns": [],
            "exercise_ids": [],
            "evidence": evidence,
            "policy": "",
            "event_id": evidence["event_id"],
            "schedule_anchor": evidence["schedule_anchor"],
            "window_starts_on": evidence["window_starts_on"],
            "window_ends_on": evidence["window_ends_on"],
            "owner_decision": evidence["owner_decision"],
            "owner_decision_id": evidence["owner_decision_id"],
            "owner_decided_on": evidence["owner_decided_on"],
            "owner_reconsider_after": evidence["owner_reconsider_after"],
        }

    def suggestion() -> dict[str, Any]:
        assert scheduled_event is not None
        evidence = scheduled_event["evidence"]
        return {
            "trigger": "scheduled",
            "block_week": scheduled_event["block_week"],
            "applied": False,
            "evidence": evidence,
            "event_id": evidence["event_id"],
            "schedule_anchor": evidence["schedule_anchor"],
            "window_starts_on": evidence["window_starts_on"],
            "window_ends_on": evidence["window_ends_on"],
            "owner_decision": evidence["owner_decision"],
            "owner_decision_id": evidence["owner_decision_id"],
            "owner_decided_on": evidence["owner_decided_on"],
            "owner_reconsider_after": evidence["owner_reconsider_after"],
        }

    applied: dict[str, Any] | None = None
    suggested: dict[str, Any] | None = None
    if presentation in ("issuance", "preview"):
        accepted = bool(
            scheduled_event is not None
            and scheduled_event["evidence"]["owner_decision"] == "accepted"
        )
        applied = scheduled_decision() if accepted else reactive
        if scheduled_event is not None and not accepted:
            owner = scheduled_event["evidence"]["owner_decision"]
            presentable = schedule.get("pending_owner_decision") is None and (
                owner is None
                or (presentation == "preview" and owner == "deferred")
                or deferral_reconsiderable()
            )
            if presentable:
                suggested = suggestion()
    elif presentation == "forecast":
        applied = reactive
        if scheduled_event is not None \
                and scheduled_event["evidence"]["owner_decision"] is None:
            suggested = suggestion()
    elif presentation in ("cli_confirmed", "cli_unconfirmed"):
        if reactive is not None:
            applied = reactive
        elif scheduled_event is not None:
            if presentation == "cli_confirmed":
                applied = scheduled_decision()
            else:
                suggested = suggestion()

    deload["derived"] = {
        "applied": applied,
        "suggestion": suggested,
        "evaluation": {
            "status": status,
            "trigger": "spinal_overload" if status == "activated" else None,
            "failures": failures,
            "spinal": spinal_eval,
            "local": local_eval,
            "scheduled": scheduled_eval,
        },
    }
    deload["applied"] = applied


def _prepare_accessory_shape(prepared: dict[str, Any]) -> None:
    """Accessory-only slot choice (schema v30), restated from rust/README.md.

    Rank the supplied pool by least recently trained (power slots last,
    template order on ties), keep each slot that still fits the target
    at its planned sets, then cap the kept slots.
    """
    facts = prepared.get("accessory_shape")
    fit = prepared.get("session_fit") or {}
    minimum = fit.get("minimum") or {}
    if facts is None:
        if minimum.get("accessories_only"):
            raise ValueError("accessories_only requires accessory_shape facts")
        return
    if not minimum.get("accessories_only"):
        raise ValueError("accessory_shape requires accessories_only")
    cfg = fit.get("config") or {}
    slots = prepared.get("slots") or []
    if any(slot.get("essential") or slot.get("role") == "main" for slot in slots):
        raise ValueError("accessory pool carries essential/main slots")
    patterns = {row["slot_id"]: row["pattern"] for row in facts["slot_patterns"]}
    end = dt.date.fromisoformat(str((prepared.get("session") or {})["date"])[:10])
    start = end - dt.timedelta(days=int(cfg["pattern_history_days"]))
    latest: dict[str, dt.date] = {}
    for row in facts["history"]:
        day = dt.date.fromisoformat(str(row["date"])[:10])
        if start <= day <= end:
            latest[row["pattern"]] = max(day, latest.get(row["pattern"], day))

    def minutes(indices: set[int]) -> float:
        total = sum(
            int(slots[i]["scheme"]["sets"])
            * (int(cfg["set_seconds"]) + int(slots[i]["scheme"].get("rest_seconds") or 0))
            for i in indices
        )
        return round(total / 60.0, 1)

    ranked = sorted(
        range(len(slots)),
        key=lambda i: (
            bool(slots[i]["scheme"].get("power")),
            latest.get(patterns[slots[i]["id"]], dt.date.min),
            i,
        ),
    )
    kept: set[int] = set()
    for index in ranked:
        if minutes(kept | {index}) <= float(minimum["target_minutes"]):
            kept.add(index)
    if not kept:
        raise ValueError("minimum session shape has no slots")
    shape = {
        "target_minutes": int(minimum["target_minutes"]),
        "before_minutes": minutes(set(range(len(slots)))),
        "pool_sets": sum(int(slot["scheme"]["sets"]) for slot in slots),
        "retained_slot_ids": [s["id"] for i, s in enumerate(slots) if i in kept],
        "omitted_slot_ids": [s["id"] for i, s in enumerate(slots) if i not in kept],
    }
    prepared["slots"] = [slot for i, slot in enumerate(slots) if i in kept]
    for slot in prepared["slots"]:
        slot["scheme"]["sets"] = min(
            int(slot["scheme"]["sets"]), int(cfg["accessory_max_sets"])
        )
    shape["shaped_sets"] = sum(int(s["scheme"]["sets"]) for s in prepared["slots"])
    prepared["resolved_accessory_shape"] = shape


def _accessory_shape_outcome(
    document: Mapping[str, Any],
    chosen: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
    sets: list[int],
    fill: list[int],
) -> dict[str, Any] | None:
    shape = document.get("resolved_accessory_shape")
    if shape is None:
        return None
    added = sum(fill)
    set_seconds = int(document["session_fit"]["config"]["set_seconds"])
    seconds = sum(
        count * (set_seconds + int(slot["scheme"].get("rest_seconds") or 0))
        for (slot, _candidate, _entry), count in zip(chosen, sets, strict=True)
    )
    return {
        "target_minutes": shape["target_minutes"],
        "before_minutes": shape["before_minutes"],
        "after_minutes": _round1(seconds / 60.0),
        "retained_slot_ids": shape["retained_slot_ids"],
        "omitted_slot_ids": shape["omitted_slot_ids"],
        "removed_sets": max(0, shape["pool_sets"] - shape["shaped_sets"] - added),
        "added_sets": added,
    }


def _prepare_illness_recovery(document: dict[str, Any]) -> None:
    """MOD-ILL-001: a recovery session is the minimum shape without a top set."""
    fit = document.get("session_fit") or {}
    recovery = fit.get("illness_recovery")
    if recovery is None:
        return
    top_set = (document.get("constraints") or {}).get("top_set")
    if isinstance(top_set, dict):
        top_set["intent"] = "off"
    minimum = fit.get("minimum")
    if not isinstance(minimum, dict) or minimum.get("accessories_only"):
        return
    minimum["target_minutes"] = (
        recovery.get("target_minutes")
        or minimum.get("target_minutes")
        or (fit.get("config") or {}).get("default_target_minutes")
    )
    minimum["requested"] = True
    minimum["include_main"] = False


def _prepare_document(document: dict[str, Any]) -> dict[str, Any]:
    """Re-derive the core-owned facts the rest of the checker consumes.

    Independent Python restatement of the core preparation (issue #98):
    hinge day, block week, DUP plan/scheme, competition window/top-set RIR,
    top-set eligibility, exposure and continuity (PR 1), the safety
    facts from the raw rows/policy (PR 2), the history facts (PR 3)
    and the volume/exposure/spinal history facts (PR 4). The checker sees the raw
    document and re-derives from its facts, never from the Rust core.
    """
    prepared = copy.deepcopy(document)
    calendar = prepared.get("calendar")
    if not isinstance(calendar, Mapping):
        raise ValueError("input calendar must be an object")
    session = prepared.get("session")
    if not isinstance(session, dict):
        raise ValueError("input session must be an object")
    hinge_flags = session.get("hinge_day_by_type")
    if not isinstance(hinge_flags, Mapping):
        raise ValueError("session.hinge_day_by_type must be an object")
    session_type = session.get("session_type")
    flag = hinge_flags.get(session_type)
    if not isinstance(flag, bool):
        raise ValueError(
            f"session.hinge_day_by_type has no boolean flag for {session_type!r}"
        )
    session["hinge_day"] = flag
    _prepare_accessory_shape(prepared)
    _prepare_illness_recovery(prepared)
    settings = prepared.get("settings") or {}
    if not isinstance(settings, Mapping):
        raise ValueError("input settings must be an object")
    constraints = prepared.get("constraints") or {}
    if not isinstance(constraints, Mapping):
        raise ValueError("input constraints must be an object")
    constraint = constraints.get("top_set")
    if not isinstance(constraint, dict):
        raise ValueError("input constraints.top_set must be an object")
    window = _prepared_competition_window(calendar, session, settings)
    constraint["blockers"] = {"taper": window == "taper"}
    constraint["top_rir"] = _prepared_top_rir(None, window, constraint)
    raw_undulation = prepared.get("undulation")
    if not isinstance(raw_undulation, Mapping):
        raise ValueError("input undulation policy must be an object")
    block_week = _prepared_block_week(calendar, session.get("date"))
    plan: list[Mapping[str, Any]] | None = None
    cycle_week: int | None = None
    if raw_undulation.get("enabled") and block_week is not None:
        cycle = int(raw_undulation["cycle_weeks"])
        if cycle > 0:
            cycle_week = ((block_week - 1) % cycle) + 1
            for entry in raw_undulation.get("weeks") or []:
                if int(entry.get("week")) == cycle_week:
                    plan = list(entry.get("plan") or [])
                    break
            if not plan:
                plan = None
                cycle_week = None
    prepared["undulation"] = (
        {"cycle_week": cycle_week, "plan": plan} if plan is not None else None
    )
    _prepare_history(prepared)
    _prepare_safety(prepared)
    _prepare_volume(prepared)
    _prepare_deload(prepared)
    for slot in prepared.get("slots") or []:
        if not isinstance(slot, dict):
            continue
        dup = _prepared_dup_slot(slot, plan or [], window, constraint, raw_undulation)
        slot["dup"] = dup
        for candidate in slot.get("candidates") or []:
            if isinstance(candidate, dict):
                _prepared_candidate_facts(
                    slot, candidate, dup, session.get("date")
                )
    return prepared


def prepare_document(document: dict[str, Any]) -> dict[str, Any]:
    """Independently re-derived document (core-owned facts filled).

    Shared with conversion diagnostics so the adapter never
    re-derives safety/selection facts itself (issue #98): the
    checker restatement is the one Python derivation, and the
    validity gate above judges the core output against it.
    """
    return _prepare_document(document)


LOAD_FACT_KINDS = {
    "e1rm", "bodyweight", "power_quality", "double_progression",
    "time_based", "not_loadable", "latest_load", "unknown",
}
LOAD_UNKNOWN_REASONS = {
    "power_quality_stop_no_load_target", "no_e1rm_basis",
    "no_working_history", "bodyweight_source_mismatch",
}


def _fact_increment(candidate: Mapping[str, Any]) -> float:
    # Equipment increment a load fact's base rounds to: the load
    # increment when stated, else the rounding increment stated
    # for every candidate (schema v21).
    increment = _num(candidate.get("load_increment_kg"))
    if increment is None or increment <= 0:
        increment = _num(candidate.get("rounding_increment_kg"))
    return increment if increment is not None and increment > 0 else UNKNOWN_INCREMENT_KG


def _solve_increment(candidate: Mapping[str, Any]) -> float:
    # Increment the solved/scaled load rounds to in the core.
    increment = _num(candidate.get("load_increment_kg"))
    return increment if increment is not None and increment > 0 else UNKNOWN_INCREMENT_KG


def _expected_base_load(candidate: Mapping[str, Any]) -> float | None:
    """Base load the fact's evidence supports, recomputed."""
    fact = candidate.get("load_fact") or {}
    kind = fact.get("kind")
    prior = _num(fact.get("prior_load_kg"))
    increment = _fact_increment(candidate)
    if kind in ("e1rm", "unknown"):
        return None
    if kind == "bodyweight":
        return 0.0
    if kind == "power_quality":
        return 0.0 if candidate.get("bodyweight") else None
    if kind == "time_based":
        if candidate.get("bodyweight"):
            return 0.0
        return _round_down(prior, increment) if prior is not None else None
    if kind == "double_progression":
        if prior is None:
            return 0.0 if candidate.get("bodyweight") else None
        if candidate.get("bodyweight") and prior == 0.0:
            return 0.0
        raw = prior + increment if fact.get("decision") == "add_increment" else prior
        return _round_down(raw, increment)
    if kind in ("not_loadable", "latest_load"):
        return _round_down(prior, increment) if prior is not None else None
    return None


def load_fact_error(
    slot: Mapping[str, Any], candidate: Mapping[str, Any]
) -> str | None:
    """First load-fact inconsistency, or None (schema v15).

    Restated from rust/README.md: the fact must match the slot
    scheme and candidate facts, carry evidence exactly when it
    carries a prior load, state a decision only for double
    progression, state an unknown reason exactly when it has no
    base load, and state the base load its evidence recomputes.
    """
    fact = candidate.get("load_fact")
    if not isinstance(fact, dict):
        return "load_fact is missing or not an object"
    kind = fact.get("kind")
    if kind not in LOAD_FACT_KINDS:
        return f"load_fact.kind {kind!r} is not a typed load shape"
    scheme = slot.get("scheme") or {}
    base = fact.get("base_load_kg")
    prior = fact.get("prior_load_kg")
    for name, value in (("base_load_kg", base), ("prior_load_kg", prior)):
        if value is not None and (
            _num(value) is None or not math.isfinite(float(value)) or float(value) < 0
        ):
            return f"{name} must be finite and non-negative"
    increment = candidate.get("load_increment_kg")
    if increment is not None and (
        _num(increment) is None or float(increment) <= 0
    ):
        return "load_increment_kg must be finite and positive"
    evidence = fact.get("evidence_ref")
    if (prior is None) != (evidence is None) or (
        evidence is not None and not str(evidence).strip()
    ):
        return "evidence_ref must be present and non-empty exactly when prior_load_kg is"
    decision = fact.get("decision")
    if kind == "double_progression":
        if decision not in ("hold_load", "add_increment"):
            return "double_progression requires a hold/add decision"
    elif decision is not None:
        return "decision is only valid for double_progression"
    reason = fact.get("unknown_reason")
    if reason is not None and reason not in LOAD_UNKNOWN_REASONS:
        return f"unknown_reason {reason!r} is not a typed reason"
    if kind == "e1rm" and reason is not None:
        return "e1rm fact carries no unknown_reason"
    if kind != "e1rm" and base is None and reason is None:
        return "a fact with no base load requires unknown_reason"
    if base is not None and reason is not None:
        return "unknown_reason requires no base load"
    if candidate.get("top_set_would_apply") is True and kind != "e1rm":
        return "top_set_would_apply requires an e1rm load fact"
    power = bool(scheme.get("power"))
    source = scheme.get("load_source")
    bodyweight = bool(candidate.get("bodyweight"))
    loadable = bool(candidate.get("loadable"))
    time_based = bool(candidate.get("time_based"))
    basis = candidate.get("e1rm_basis")
    if kind == "e1rm":
        if power or source != "e1rm":
            return "e1rm fact requires a non-power e1rm scheme"
        if not loadable or time_based:
            return "e1rm fact requires a loadable, non-time-based exercise"
        if basis is None:
            return "e1rm fact requires an e1rm basis"
        if base is not None or prior is not None:
            return "e1rm fact carries no base/prior load; the core solves it"
    elif kind == "bodyweight":
        if power or time_based:
            return "bodyweight fact requires a non-power, non-time exercise"
        if not bodyweight:
            return "bodyweight fact requires a bodyweight exercise"
    elif kind == "power_quality":
        if not power:
            return "power_quality fact requires a power scheme"
        if not str(scheme.get("quality_stop") or "").strip():
            return "power_quality fact requires a quality_stop rule"
        if reason is not None and reason != "power_quality_stop_no_load_target":
            return "power_quality unknown reason must be power_quality_stop_no_load_target"
        if bodyweight and base != 0.0:
            return "bodyweight power work has a zero base load"
        if not bodyweight and base is not None:
            return "implement power work has no load target; base must be unknown"
    elif kind == "double_progression":
        if power or time_based or source != "double_progression":
            return (
                "double_progression fact requires a non-power, non-time "
                "double-progression scheme"
            )
        if not loadable and not bodyweight:
            return "a not-loadable non-bodyweight exercise uses the not_loadable fact"
        if reason is not None and reason != "no_working_history":
            return "double_progression unknown reason must be no_working_history"
    elif kind == "time_based":
        if power or not time_based:
            return "time_based fact requires a non-power scheme and a time-based exercise"
        if reason is not None and reason != "no_working_history":
            return "time_based unknown reason must be no_working_history"
    elif kind == "not_loadable":
        if power or time_based or loadable or bodyweight:
            return (
                "not_loadable fact requires a non-power, non-time, "
                "not-loadable, non-bodyweight exercise"
            )
        if reason is not None and reason != "no_working_history":
            return "not_loadable unknown reason must be no_working_history"
    elif kind == "latest_load":
        if power or time_based or source != "e1rm":
            return "latest_load fact requires a non-power, non-time e1rm scheme"
        if not loadable:
            return "latest_load fact requires a loadable exercise"
        if basis is not None:
            return "latest_load fact requires no e1rm basis; use e1rm"
        if prior is None:
            return "latest_load fact requires a prior working load"
    elif kind == "unknown":
        if base is not None or prior is not None:
            return "unknown fact carries no base/prior load"
        if reason == "no_e1rm_basis":
            if power or source != "e1rm":
                return "no_e1rm_basis requires a non-power e1rm scheme"
            if basis is not None:
                return "no_e1rm_basis requires no e1rm basis"
        elif reason == "bodyweight_source_mismatch":
            if source != "bodyweight" or bodyweight:
                return (
                    "bodyweight_source_mismatch requires a bodyweight "
                    "scheme on a non-bodyweight exercise"
                )
        else:
            return (
                "unknown fact reason must be no_e1rm_basis or "
                "bodyweight_source_mismatch"
            )
    if kind != "e1rm":
        expected = _expected_base_load(candidate)
        if (base is None) != (expected is None) or (
            base is not None
            and expected is not None
            and abs(float(base) - expected) > 1e-9
        ):
            return (
                f"base_load_kg {base!r} disagrees with the "
                f"evidence-recomputed base {expected!r}"
            )
    return None


def hard_exclusion_reason(
    slot: dict[str, Any], candidate: dict[str, Any], eligibility: dict[str, Any]
) -> str | None:
    """First hard eligibility reason for a candidate, or None if assignable.

    Restated from rust/README.md (eligibility): pattern disabled, pattern
    not permitted (including unclassified), constraint veto, injury
    exclusion, then suitability. Unrated is assignable only when
    ``require_can_do`` is off; a rated cannot-do / will-not-do / feels-bad
    never assigns.
    """
    if candidate.get("pattern_disabled"):
        return "pattern_disabled"
    pattern = candidate.get("pattern")
    if pattern is None or pattern not in (slot.get("permitted_patterns") or []):
        return "pattern_not_permitted"
    if candidate.get("vetoed"):
        return "constraint_veto"
    if candidate.get("injury_excluded"):
        return "injury_excluded"
    suitability = candidate.get("suitability")
    if suitability is None:
        return "unrated" if eligibility.get("require_can_do") else None
    if not suitability.get("can_do"):
        return "cannot_do"
    if not suitability.get("will_do"):
        return "will_do"
    if suitability.get("feels_bad"):
        return "feels_bad"
    return None


def _eligible(slot: dict[str, Any], eligibility: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        c
        for c in slot.get("candidates") or []
        if hard_exclusion_reason(slot, c, eligibility) is None
    ]


def _continuity_fixed(band: str, settings: dict[str, Any]) -> float:
    """Fixed multiplier per band; short is the identity (RIR-only)."""
    return {
        "short": 1.0,
        "medium": float(settings["continuity_medium_multiplier"]),
        "long": float(settings["continuity_long_multiplier"]),
    }[band]


def _continuity_decision(
    candidate: dict[str, Any],
    modifiers: dict[str, Any],
    settings: dict[str, Any],
) -> dict[str, Any] | None:
    """One candidate's continuity decision, restated from the README.

    Band from the supplied cut-points (short included), factor
    calibrated when the band estimate applied one else fixed,
    RIR bump on every band, anchor cap medium/long only. Unknown
    or sub-short gap: no continuity.
    """
    continuity = candidate.get("continuity") or {}
    gap = continuity.get("gap_days")
    if gap is None:
        return None
    gap = int(gap)
    if gap >= int(settings["continuity_long_gap_days"]):
        band = "long"
    elif gap >= int(settings["continuity_medium_gap_days"]):
        band = "medium"
    elif gap >= int(settings["continuity_short_gap_days"]):
        band = "short"
    else:
        return None
    fixed = _continuity_fixed(band, settings)
    estimate = (
        ((modifiers.get("continuity_calibration") or {}).get("bands") or {}).get(band)
        or {}
    )
    calibrated = estimate.get("status") == "applied" and estimate.get("factor") is not None
    factor = float(estimate["factor"]) if calibrated else fixed
    anchor_cap = None
    if band != "short" and continuity.get("anchor_e1rm_kg") is not None:
        anchor_cap = float(continuity["anchor_e1rm_kg"]) * (
            1.0 + float(settings["continuity_anchor_max_excess"])
        )
    return {
        "band": band,
        "gap_days": gap,
        "factor": factor,
        "fixed_factor": fixed,
        "calibrated": calibrated,
        "calibrated_n": int(estimate.get("n") or 0) if calibrated else 0,
        "rir_add": int(settings["continuity_rir_bump"]),
        "anchor_cap_kg": anchor_cap,
    }


def _continuity_fact_violations(document: dict[str, Any]) -> list[str]:
    """Calibration fact consistency, re-derived from its own gates.

    Status and factor must follow the adapter gating order
    (insufficient, uncertain, disabled, report-only, then
    relax-blocked / equals-fixed / applied) from the supplied
    counts, interval, median, fixed multiplier and YAML gates —
    a fact that disagrees with its gates is malformed, exactly
    as the core validation judges it.
    """
    modifiers = document.get("modifiers") or {}
    settings = (document.get("settings") or {}).get("modifiers") or {}
    calibration = modifiers.get("continuity_calibration")
    if not isinstance(calibration, dict):
        return ["modifiers.continuity_calibration is missing or not an object"]
    problems: list[str] = []
    bands = calibration.get("bands") or {}
    confidence = _num(calibration.get("confidence"))
    if confidence is None or not 0.0 < confidence < 1.0:
        problems.append("continuity_calibration.confidence outside (0, 1)")
    max_ci_width = _num(calibration.get("max_ci_width"))
    factor_floor = _num(calibration.get("factor_floor"))
    if max_ci_width is None or max_ci_width < 0:
        problems.append("continuity_calibration.max_ci_width out of range")
    if factor_floor is None or not 0.0 <= factor_floor <= 1.0:
        problems.append("continuity_calibration.factor_floor out of range")
    n_total = calibration.get("n_total")
    band_total = sum(
        int((bands.get(band) or {}).get("n") or 0)
        for band in ("short", "medium", "long")
    )
    if n_total != band_total:
        problems.append("continuity_calibration.n_total disagrees with band counts")
    short = settings.get("continuity_short_gap_days")
    medium = settings.get("continuity_medium_gap_days")
    long = settings.get("continuity_long_gap_days")
    if not (
        isinstance(short, int) and isinstance(medium, int) and isinstance(long, int)
        and 0 < short < medium < long
    ):
        problems.append("continuity gap cut-points must satisfy 0 < short < medium < long")
        return problems
    for band in ("short", "medium", "long"):
        estimate = bands.get(band)
        if not isinstance(estimate, dict):
            problems.append(f"continuity_calibration.bands.{band} is missing")
            continue
        fixed = _continuity_fixed(band, settings)
        n = int(estimate.get("n") or 0)
        median = _num(estimate.get("median"))
        ci_low = _num(estimate.get("ci_low"))
        ci_high = _num(estimate.get("ci_high"))
        factor = _num(estimate.get("factor"))
        if not str(estimate.get("reason") or ""):
            problems.append(f"continuity_calibration.{band}.reason must state why")
        if ci_low is not None and ci_high is not None and ci_low > ci_high:
            problems.append(f"continuity_calibration.{band} interval is inverted")
        if n < int(calibration.get("min_returns_per_band") or 0) or int(
            n_total or 0
        ) < int(calibration.get("min_total_returns") or 0):
            expected = "insufficient"
        elif ci_low is None or ci_high is None or (
            max_ci_width is not None and ci_high - ci_low > max_ci_width
        ):
            expected = "uncertain"
        elif not calibration.get("enabled"):
            expected = "disabled"
        elif not calibration.get("apply"):
            expected = "report_only"
        elif median is None:
            problems.append(f"continuity_calibration.{band} gated ok without a median")
            continue
        elif not calibration.get("allow_relax_fixed") and median > fixed:
            expected = "relax_blocked"
        else:
            candidate = median if calibration.get("allow_relax_fixed") else min(median, fixed)
            derived = max(factor_floor or 0.0, min(1.0, candidate))
            expected = "equals_fixed" if abs(derived - fixed) < 1e-9 else "applied"
        if estimate.get("status") != expected:
            problems.append(
                f"continuity_calibration.{band}.status "
                f"{estimate.get('status')!r} != recomputed {expected!r}"
            )
        if expected == "applied":
            if factor is None or median is None:
                problems.append(f"continuity_calibration.{band} applied without a factor")
            else:
                candidate = (
                    median if calibration.get("allow_relax_fixed") else min(median, fixed)
                )
                derived = max(factor_floor or 0.0, min(1.0, candidate))
                if abs(factor - derived) > 0.00005 + EPS or not 0.0 < factor <= 1.0:
                    problems.append(
                        f"continuity_calibration.{band}.factor disagrees with median/gates"
                    )
        elif factor is not None:
            problems.append(
                f"continuity_calibration.{band} carries a factor it did not apply"
            )
    return problems


def _continuity_outcome(
    document: dict[str, Any],
    chosen: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
    reductions: list[dict[str, Any]],
) -> tuple[dict[str, Any], tuple[str, str] | None]:
    """Expected diagnostics.continuity + MOD-GAP-001 warning."""
    modifiers = document.get("modifiers") or {}
    settings = (document.get("settings") or {}).get("modifiers") or {}
    calibration = modifiers.get("continuity_calibration") or {}
    bands_in = calibration.get("bands") or {}
    bands: dict[str, Any] = {}
    for band in ("short", "medium", "long"):
        estimate = bands_in.get(band) or {}
        fixed = _continuity_fixed(band, settings)
        applied = estimate.get("status") == "applied"
        bands[band] = {
            "band": band,
            "n": int(estimate.get("n") or 0),
            "median": (
                None if estimate.get("median") is None
                else round(float(estimate["median"]), 4)
            ),
            "ci_low": (
                None if estimate.get("ci_low") is None
                else round(float(estimate["ci_low"]), 4)
            ),
            "ci_high": (
                None if estimate.get("ci_high") is None
                else round(float(estimate["ci_high"]), 4)
            ),
            "fixed": fixed,
            "factor": float(estimate["factor"]) if applied else fixed,
            "status": estimate.get("status"),
            "applied": applied,
            "reason": estimate.get("reason"),
        }
    items = []
    for (slot, candidate, _entry), row in zip(chosen, reductions, strict=True):
        decision = row.get("continuity")
        if decision is None:
            continue
        items.append(
            {
                "slot_id": slot["id"],
                "exercise_id": candidate.get("exercise_id"),
                "band": decision["band"],
                "gap_days": decision["gap_days"],
                "factor": decision["factor"],
                "calibrated": decision["calibrated"],
                "rir_add": decision["rir_add"],
                "bodyweight_set_loss": bool(row.get("bodyweight_set_loss")),
            }
        )
    outcome = {
        "n_total": int(calibration.get("n_total") or 0),
        "applied": any(row["applied"] for row in bands.values()),
        "confidence": float(calibration.get("confidence") or 0.0),
        "note": (
            "Fixed continuity remains the fallback; a calibrated factor is used only "
            "when the band has enough returns and a tight bootstrap interval."
        ),
        "bands": bands,
        "items": items,
    }
    warning = None
    if items:
        amended = []
        for item in items:
            calibrated = (
                f", calibrated from {int((bands_in.get(item['band']) or {}).get('n') or 0)} "
                f"returns (fixed {_continuity_fixed(item['band'], settings):.2f})"
                if item["calibrated"]
                else ""
            )
            set_loss = (
                ", one set removed (bodyweight)" if item["bodyweight_set_loss"] else ""
            )
            amended.append(
                f"{item['exercise_id']} ({item['gap_days']}-day {item['band']} gap, "
                f"x{item['factor']:.3f}{calibrated}{set_loss})"
            )
        warning = (
            "continuity",
            "MOD-GAP-001: return-after-gap continuity amended "
            + ", ".join(amended)
            + f"; RIR +{int(settings['continuity_rir_bump'])}",
        )
    return outcome, warning


def _adjusted_e1rm(
    raw_kg: float,
    slot: dict[str, Any],
    candidate: dict[str, Any],
    modifiers: dict[str, Any],
    settings: dict[str, Any],
) -> tuple[float, int, int | None]:
    """(adjusted e1RM, RIR add, RIR floor) per the README modifier rules.

    Flare/continuity only (issue #88 removed the invented
    readiness/taper modifiers): flare reduction and RIR floors,
    continuity calibrated-else-fixed scaling (short band RIR-only
    unless calibrated) with anchor cap, combined factor clamped
    to the supplied bounds. Readiness is retired; the injury
    ceiling, per-lift step and deload arithmetic are re-derived
    separately in `_reduction` (schema v7, issue #96 PR A) and
    applied on top of this. Unknown inputs are neutral.
    """
    factor = 1.0
    rir_add = 0
    rir_floor: int | None = None

    severity = _flare_severity(modifiers)
    spinal_loading = (candidate.get("spinal_cost") or 0) > 0
    if severity == "full":
        if slot.get("role") == "main" or spinal_loading:
            factor *= float(settings["flare_load_multiplier"])
            rir_floor = int(settings["flare_rir_floor"])
    elif severity == "mild" and slot.get("role") == "main":
        rir_floor = int(settings["mild_flare_rir_floor"])

    anchor_cap: float | None = None
    decision = _continuity_decision(candidate, modifiers, settings)
    if decision is not None:
        factor *= decision["factor"]
        rir_add += decision["rir_add"]
        anchor_cap = decision["anchor_cap_kg"]

    factor = max(float(settings["min_factor"]), min(float(settings["max_factor"]), factor))
    adjusted = raw_kg * factor
    if anchor_cap is not None:
        adjusted = min(adjusted, anchor_cap)
    return adjusted, rir_add, rir_floor



def _final_scheme(
    slot: dict[str, Any], candidate: dict[str, Any]
) -> tuple[str | None, int, int, bool]:
    """Final DUP scheme (name, reps_low, reps_high, fallback_used).

    Restated from rust/README.md programme shaping (issue #96): power
    slots never undulate; the fallback applies exactly when the plan
    scheme excludes the chosen exercise and no override re-allows it.
    """
    scheme = slot["scheme"]
    dup = slot.get("dup")
    if not dup or scheme.get("power"):
        return None, int(scheme["reps_low"]), int(scheme["reps_high"]), False
    exercise_id = candidate.get("exercise_id")
    excluded = exercise_id in (dup.get("excluded_exercise_ids") or ()) and (
        exercise_id not in (dup.get("override_exercise_ids") or ())
    )
    if excluded:
        return (
            str(dup["fallback_name"]),
            int(dup["fallback_reps_low"]),
            int(dup["fallback_reps_high"]),
            True,
        )
    return str(dup["scheme_name"]), int(dup["reps_low"]), int(dup["reps_high"]), False


def _under_mev_plan(
    document: dict[str, Any],
    chosen: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
) -> tuple[list[int], dict[str, Any]]:
    """Recompute the under-MEV obligation (issue #96).

    First eligible non-essential item per under group (sorted group
    order); injury, no-accessory and time-target blocks documented. The time block is judged on the
    evaluator estimate (template sets + warm-up allowance) plus each
    accepted addition, against the supplied target.
    """
    cfg = document.get("under_mev") or {}
    outcome: dict[str, Any] = {
        "applied": False,
        "changes": [],
        "exercise_ids": [],
        "injury_blocked": [],
        "blocked": [],
    }
    added = [0] * len(chosen)
    if not cfg.get("enabled"):
        return added, outcome
    time_settings = (document.get("settings") or {}).get("time") or {}
    estimate = (
        sum(
            float(slot["scheme"]["sets"])
            * (
                float(time_settings.get("set_seconds") or 0.0)
                + float(slot["scheme"].get("rest_seconds") or 0)
            )
            for slot, _c, _e in chosen
        )
        / 60.0
        + float(time_settings.get("warmup_estimate_minutes") or 0.0)
    ) if chosen else 0.0
    target = (document.get("constraints") or {}).get("time_target_minutes")
    under = sorted(
        (
            row
            for row in cfg.get("groups") or []
            if isinstance(row, dict) and row.get("status") == "under"
        ),
        key=lambda row: str(row.get("group")),
    )
    for row in under:
        group = str(row.get("group"))
        position = next(
            (
                index
                for index, (slot, candidate, _e) in enumerate(chosen)
                if not slot.get("essential")
                and candidate.get("volume_target_key") == group
            ),
            None,
        )
        if position is None and cfg.get("allow_main_top_up"):
            position = next(
                (
                    index
                    for index, (slot, candidate, _e) in enumerate(chosen)
                    if slot.get("essential")
                    and candidate.get("volume_target_key") == group
                ),
                None,
            )
        if position is None:
            outcome["blocked"].append(
                {
                    "group": group,
                    "reason": "no_eligible_accessory",
                    "region": row.get("blocked_region"),
                }
            )
            continue
        if row.get("blocked_region"):
            outcome["injury_blocked"].append(
                {"key": group, "region": row["blocked_region"]}
            )
            outcome["blocked"].append(
                {"group": group, "reason": "injury", "region": row["blocked_region"]}
            )
            continue
        slot, candidate, _entry = chosen[position]
        add = int(cfg.get("add_sets") or 0)
        cost = (
            add
            * (
                float(time_settings.get("set_seconds") or 0.0)
                + float(slot["scheme"].get("rest_seconds") or 0)
            )
            / 60.0
        )
        if target is not None and estimate + cost > float(target) + EPS:
            outcome["blocked"].append(
                {"group": group, "reason": "time_target", "region": None}
            )
            continue
        estimate += cost
        added[position] += add
        outcome["applied"] = True
        outcome["changes"].append(f"{group}:{candidate.get('exercise_id')}+{add}")
        outcome["exercise_ids"].append(candidate.get("exercise_id"))
    return added, outcome


def _reduction(
    slot: dict[str, Any],
    candidate: dict[str, Any],
    document: dict[str, Any],
    *,
    pre_sets: int,
    reps_low: int,
    flare_adjusted: float | None,
    flare_rir_add: int,
    flare_rir_floor: int | None,
) -> dict[str, Any]:
    """Re-derive the injury/per-lift/deload reduction for one slot.

    Restated from rust/README.md load reduction (schema v7, issue
    #96 PR A): ceiling score band from the supplied YAML bands, one
    step down when the per-lift adjustment triggers (weighted mean
    of component deviations, corroborating component required), then
    the deload as the most restrictive single factor in scope.
    """
    settings = (document.get("settings") or {}).get("load_adjustment") or {}
    facts = candidate.get("load_adjustment") or {}
    components = {
        str(name): float(value)
        for name, value in (facts.get("lift_components") or {}).items()
    }
    weights = {
        str(name): float(value)
        for name, value in (settings.get("lift_weights") or {}).items()
    }
    present = {name: value for name, value in components.items() if name in weights}
    if present:
        total = sum(weights[name] for name in present)
        lift_adj = (
            sum(weights[name] * (value - 0.5) for name, value in present.items())
            / total
        )
        corroborated = any(
            name in present for name in settings.get("lift_corroborating") or []
        )
        triggered = corroborated and lift_adj <= float(
            settings.get("lift_trigger_threshold") or 0.0
        )
    else:
        lift_adj, triggered = 0.0, False
    raw_ceiling = facts.get("injury_ceiling")
    ceiling = float(raw_ceiling) if isinstance(raw_ceiling, (int, float)) else 1.0
    score = min(1.0, ceiling)
    bands = settings.get("factor_bands") or []
    band_factor, band_bump = 1.0, 0
    for band in bands:
        if score >= float(band["min_score"]):
            band_factor, band_bump = float(band["factor"]), int(band["rir_bump"])
            break
    else:
        if bands:
            band_factor = float(bands[-1]["factor"])
            band_bump = int(bands[-1]["rir_bump"])
    factor, rir_bump = band_factor, band_bump
    if triggered:
        ladder = [(float(b["factor"]), int(b["rir_bump"])) for b in bands]
        stepped = None
        for index, (band_value, _band_rir) in enumerate(ladder):
            if abs(band_value - factor) < 1e-9:
                stepped = (
                    ladder[index + 1] if index + 1 < len(ladder) else (band_value, rir_bump)
                )
                break
        if stepped is None:
            for band_value, band_rir in ladder:
                if band_value < factor - 1e-9:
                    stepped = (band_value, band_rir)
                    break
        if stepped is not None:
            factor, rir_bump = stepped[0], max(rir_bump, stepped[1])
    lift_stepped = bool(triggered and factor < band_factor - 1e-9)
    reduced = factor < 1.0 - 1e-9 or rir_bump > 0
    refs: list[str] = []
    if reduced:
        if ceiling < 1.0:
            refs.append(f"injury_ceiling:{ceiling:.2f}")
        if lift_stepped:
            refs.append(f"per_lift_adjustment:{lift_adj:+.3f}")
    modifier_settings_early = (document.get("settings") or {}).get("modifiers") or {}
    continuity = _continuity_decision(
        candidate, document.get("modifiers") or {}, modifier_settings_early
    )
    continuity_factor = float(continuity["factor"]) if continuity else 1.0
    if continuity is not None:
        refs.append("MOD-GAP-001")
    scheme = slot["scheme"]
    basis = candidate.get("e1rm_basis")
    core_solved = (candidate.get("load_fact") or {}).get("kind") == "e1rm"
    if scheme.get("power"):
        base_rir = None
    elif core_solved:
        base_rir = scheme.get("rir_low")
        if base_rir is not None:
            base_rir = _saturating_rir_add(int(base_rir), flare_rir_add)
            if flare_rir_floor is not None:
                base_rir = max(base_rir, flare_rir_floor)
    else:
        base_rir = scheme.get("rir_low")
        if base_rir is not None and continuity is not None:
            base_rir = _saturating_rir_add(int(base_rir), int(continuity["rir_add"]))
    bumped_rir = (
        min(int(settings.get("rir_cap") or 0), int(base_rir) + rir_bump)
        if base_rir is not None
        else None
    )
    injury_base_rir = scheme.get("rir_low")
    injury_bumped_rir = (
        min(int(settings.get("rir_cap") or 0), int(injury_base_rir) + rir_bump)
        if injury_base_rir is not None
        else None
    )
    deload = document.get("deload") or {}
    cfg = deload.get("config") or {}
    decision = deload.get("applied")
    in_scope = bool(
        decision
        and (
            decision.get("scope") == "full"
            or candidate.get("exercise_id") in (decision.get("exercise_ids") or [])
        )
        and (cfg.get("include_essential") or not slot.get("essential"))
    )
    fact_base = _num((candidate.get("load_fact") or {}).get("base_load_kg"))
    bodyweight_set_loss = bool(
        continuity_factor < 1.0 - 1e-9
        and candidate.get("bodyweight")
        and not (fact_base is not None and fact_base > 0)
        and not core_solved
    )
    sets = max(1, pre_sets - 1) if bodyweight_set_loss else pre_sets
    continuity_sets = sets
    deload_ratio = 1.0
    changed_sets = changed_load = rir_capped = False
    effective_rir = bumped_rir
    # A frozen decision reduces load only (schema v28).
    shape_in_scope = in_scope and deload.get("frozen_decision") is None
    if in_scope:
        if shape_in_scope:
            sets = min(
                continuity_sets,
                max(
                    int(cfg.get("minimum_sets") or 0),
                    continuity_sets - int(cfg.get("set_reduction") or 0),
                ),
            )
            changed_sets = sets != continuity_sets
        if core_solved and flare_adjusted is not None and basis and float(basis["kg"]) > 0:
            prior = flare_adjusted * factor / float(basis["kg"])
        else:
            prior = factor * continuity_factor
        prior = max(1e-9, prior)
        if float(cfg.get("load_multiplier") or 1.0) < prior:
            deload_ratio = float(cfg["load_multiplier"]) / prior
            changed_load = bool(candidate.get("loadable")) and not scheme.get("power")
        if shape_in_scope and effective_rir is not None:
            raised = int(effective_rir) + int(cfg.get("rir_add") or 0)
            if candidate.get("primary_compound"):
                capped = min(int(cfg.get("primary_rir_cap") or 0), raised)
                rir_capped = capped != raised
                effective_rir = capped
            else:
                effective_rir = min(MAX_WORKING_RIR, raised)
        refs.append("MOD-DELOAD-001")
    # Back-flare hold/dose (schema v8), restated: hold floors RIR
    # at the supplied mild/full floor and reviews unchanged at/above
    # it; dose caps sets/load on a full flare only, reviewed when
    # the dose would not change a bodyweight item within the cap.
    flare_state = "none"
    dose: dict[str, Any] | None = None
    hold_raised = False
    hold_resolve_ratio = 1.0
    flare_facts = document.get("back_flare")
    modifier_settings = (document.get("settings") or {}).get("modifiers") or {}
    if flare_facts:
        policy = candidate.get("back_flare_policy") or "none"
        severity = flare_facts.get("severity")
        if policy == "hold":
            if effective_rir is not None:
                floor = int(
                    modifier_settings[
                        "mild_flare_rir_floor"
                        if severity == "mild"
                        else "flare_rir_floor"
                    ]
                )
                if int(effective_rir) < floor:
                    before_hold = (
                        int(injury_bumped_rir)
                        if injury_bumped_rir is not None else int(effective_rir)
                    )
                    hold_resolve_ratio = (
                        1.0 + (reps_low + before_hold) / 30.0
                    ) / (1.0 + (reps_low + floor) / 30.0)
                    effective_rir = floor
                    hold_raised = True
                    flare_state = "hold"
                    refs.append("MOD-BACK-001")
                    if flare_facts.get("on"):
                        refs.append(f"symptom:{flare_facts['on']}")
                else:
                    flare_state = "reviewed"
            else:
                flare_state = "hold"
        elif policy == "dose":
            if severity == "full":
                capped_sets = min(sets, int(flare_facts["erector_sets"]))
                ceiling = flare_facts.get("erector_dose") or {}
                differs = (
                    capped_sets != sets
                    or not candidate.get("bodyweight")
                    or ceiling.get("kind") == "added_kg"
                )
                sets = capped_sets
                dose = dict(ceiling)
                if differs:
                    flare_state = "dose"
                    refs.append("MOD-BACK-001")
                    if flare_facts.get("on"):
                        refs.append(f"symptom:{flare_facts['on']}")
                else:
                    flare_state = "reviewed"
            else:
                flare_state = "dose"
    # Automatic load-stack cap (schema v8): cumulative factor from
    # the same components the item recorded; dose/power exempt.
    stack_floor = float(modifier_settings["automatic_load_stack_floor"])
    if core_solved and flare_adjusted is not None and basis and float(basis["kg"]) > 0:
        cumulative = flare_adjusted * factor * deload_ratio / float(basis["kg"])
    elif core_solved:
        cumulative = factor * deload_ratio
    else:
        builder_factor = (
            float(candidate.get("decay_factor") or 1.0)
            if scheme.get("load_source") == "e1rm" and basis is not None
            else 1.0
        )
        cumulative = builder_factor * continuity_factor * factor * deload_ratio
    stack_capped = bool(
        dose is None
        and not scheme.get("power")
        and 0.0 < cumulative < stack_floor - 1e-9
    )
    stack_raise = stack_floor / cumulative if stack_capped else 1.0
    if stack_capped:
        refs.append("automatic_load_cap")
    resolve_ratio = 1.0
    if (
        injury_base_rir is not None
        and injury_bumped_rir is not None
        and rir_bump > 0
        and int(injury_bumped_rir) > int(injury_base_rir)
    ):
        resolve_ratio = (1.0 + (reps_low + int(injury_base_rir)) / 30.0) / (
            1.0 + (reps_low + int(injury_bumped_rir)) / 30.0
        )
    return {
        "sets": sets,
        "effective_rir": effective_rir,
        "adjusted_e1rm_kg": (
            flare_adjusted * factor * deload_ratio
            * (stack_raise if core_solved else 1.0)
            if flare_adjusted is not None
            else None
        ),
        "load_reduction": {
            "injury_ceiling": ceiling,
            "factor": factor,
            "rir_bump": rir_bump,
            "lift_adjustment": lift_adj,
            "lift_triggered": triggered,
            "deload_applied": in_scope,
            "deload_load_ratio": deload_ratio,
            "supplied_load_ratio": (
                continuity_factor * factor * resolve_ratio * deload_ratio
                * hold_resolve_ratio * stack_raise
            ),
            "continuity_band": continuity["band"] if continuity else None,
            "continuity_factor": continuity_factor,
            "continuity_calibrated": bool(continuity and continuity["calibrated"]),
            "rationale_refs": refs,
        },
        "per_lift": {
            "exercise_id": candidate.get("exercise_id"),
            "adjustment": round(lift_adj, 3),
            "triggered": triggered,
            "components": {
                name: round(value, 3) for name, value in components.items()
            },
            "n_sets": int(facts.get("lift_n_sets") or 0),
            "last_date": facts.get("lift_last_date"),
        },
        "reduced": reduced,
        "lift_stepped": lift_stepped,
        "deload_changed_sets": changed_sets,
        "deload_changed_load": changed_load,
        "deload_rir_capped": rir_capped,
        "flare_state": flare_state,
        "cumulative_factor": stack_floor if stack_capped else cumulative,
        "dose": dose,
        "hold_raised": hold_raised,
        "stack_capped": stack_capped,
        "core_solved": core_solved,
        "continuity": continuity,
        "bodyweight_set_loss": bodyweight_set_loss,
    }


def _expected_load(
    slot: dict[str, Any],
    candidate: dict[str, Any],
    document: dict[str, Any],
    *,
    pre_sets: int,
) -> dict[str, Any]:
    """Expected load fields for one chosen slot, from the input facts."""
    scheme = slot["scheme"]
    basis = candidate.get("e1rm_basis")
    flare_adjusted: float | None = None
    rir_add = 0
    rir_floor: int | None = None
    if basis is not None:
        flare_adjusted, rir_add, rir_floor = _adjusted_e1rm(
            float(basis["kg"]),
            slot,
            candidate,
            document.get("modifiers") or {},
            (document.get("settings") or {}).get("modifiers") or {},
        )
    reduction = _reduction(
        slot,
        candidate,
        document,
        pre_sets=pre_sets,
        reps_low=_final_scheme(slot, candidate)[1],
        flare_adjusted=flare_adjusted,
        flare_rir_add=rir_add,
        flare_rir_floor=rir_floor,
    )
    adjusted = reduction["adjusted_e1rm_kg"]
    expected: dict[str, Any] = {
        "adjusted_e1rm_kg": adjusted,
        "flare_adjusted_e1rm_kg": flare_adjusted,
        "load_kg": None,
        "load_unknown_reason": None,
        "needs_load_basis": False,
        "effective_rir": reduction["effective_rir"],
        "reduction": reduction,
    }
    if reduction["dose"] is not None:
        # The erector-dose ceiling is the load, never an unknown.
        expected["load_kg"] = _dose_load_kg(reduction["dose"])
        return expected
    fact = candidate.get("load_fact") or {}
    kind = fact.get("kind")
    increment = _solve_increment(candidate)
    if kind == "e1rm":
        if adjusted is None:
            expected["load_unknown_reason"] = "no_e1rm_basis"
            expected["needs_load_basis"] = True
            return expected
        effective_rir = int(reduction["effective_rir"])
        raw = _epley_load(adjusted, _final_scheme(slot, candidate)[1], effective_rir)
        expected["load_kg"] = _round_down(raw, increment)
        expected["effective_rir"] = effective_rir
        return expected
    # Supplied shape: the validated base scaled by the combined
    # modifier ratio, rounded down — decided in the core.
    base = _num(fact.get("base_load_kg"))
    if base is None:
        expected["load_unknown_reason"] = fact.get("unknown_reason")
        expected["needs_load_basis"] = fact.get("unknown_reason") == "no_e1rm_basis"
    else:
        ratio = float(reduction["load_reduction"]["supplied_load_ratio"])
        expected["load_kg"] = _round_down(base * ratio, increment)
    if scheme.get("power"):
        expected["effective_rir"] = None
    return expected


def _expected_shape(
    slot: dict[str, Any],
    candidate: dict[str, Any],
    document: dict[str, Any],
    adjusted: float | None,
    *,
    effective_sets: int | None,
    reduction: dict[str, Any],
) -> dict[str, Any] | None:
    """Expected groups of a kept shape (schema v29): a load per group, or none."""
    shape = slot["group_shape"]
    scheme = slot["scheme"]
    sets = int(effective_sets if effective_sets is not None else scheme["sets"])
    if scheme.get("power") or sum(int(group["sets"]) for group in shape) != sets:
        return None
    effective = reduction.get("effective_rir")
    base = scheme.get("rir_low")
    added = 0
    if effective is not None and base is not None:
        added = max(0, int(effective) - int(base))
    floor = None
    flare = document.get("back_flare")
    if flare and candidate.get("back_flare_policy") == "hold":
        modifiers = (document.get("settings") or {}).get("modifiers") or {}
        floor = modifiers.get(
            "mild_flare_rir_floor" if flare.get("severity") == "mild"
            else "flare_rir_floor"
        )
    dose = reduction.get("dose")
    fact = candidate.get("load_fact") or {}
    ratio = float((reduction.get("load_reduction") or {}).get("supplied_load_ratio") or 1.0)
    increment = _num(candidate.get("load_increment_kg"))
    inc = increment if increment is not None and increment > 0 else UNKNOWN_INCREMENT_KG
    groups: list[dict[str, Any]] = []
    for group in shape:
        rir = group.get("rir")
        if rir is not None:
            rir = min(MAX_WORKING_RIR, int(rir) + added)
            if floor is not None:
                rir = max(rir, int(floor))
        if dose:
            load = _num(dose.get("kg")) or 0.0
        elif fact.get("kind") == "e1rm":
            if adjusted is None:
                return None
            load = _round_down(
                _epley_load(adjusted, int(group["reps_low"]), int(rir or 0)), inc
            )
        else:
            supplied = _num(fact.get("base_load_kg"))
            if supplied is None:
                return None
            load = _round_down(supplied * ratio, inc)
        groups.append({
            "sets": group["sets"], "reps_low": group["reps_low"],
            "reps_high": group["reps_high"], "rir": rir, "load_kg": load,
        })
    return {
        "status": "applied", "reason": None,
        "top_set": groups[0], "back_offs": groups[1:],
    }


def _expected_top_set(
    slot: dict[str, Any],
    candidate: dict[str, Any],
    document: dict[str, Any],
    adjusted: float | None,
    *,
    effective_sets: int | None = None,
    reduction: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Expected top-set block for a chosen slot (None for non-main)."""
    if slot.get("group_shape"):
        return _expected_shape(
            slot, candidate, document, adjusted,
            effective_sets=effective_sets, reduction=reduction or {},
        )
    if slot.get("role") != "main":
        return None
    constraint = (document.get("constraints") or {}).get("top_set") or {}
    modifiers = document.get("modifiers") or {}
    intent = constraint.get("intent")

    def block(status: str, reason: str | None) -> dict[str, Any]:
        return {"status": status, "reason": reason, "top_set": None, "back_offs": []}

    if intent == "off":
        return block("not_applicable", "intent_off")
    scheme = slot["scheme"]
    sets = int(effective_sets if effective_sets is not None else scheme["sets"])
    blocked_status = "fallback" if intent != "required" else "unsatisfied"
    blockers = constraint.get("blockers") or {}
    # Blockers before the set-count check (schema v7): an applied
    # deload that also cut the main lift to one set reports the
    # deload. The deload blocker derives from the decision fact.
    blocker: str | None = None
    if (document.get("deload") or {}).get("applied"):
        blocker = "deload"
    elif blockers.get("taper"):
        blocker = "taper"
    elif _flare_severity(modifiers) == "full":
        blocker = "flare"
    elif (reduction or {}).get("hold_raised"):
        blocker = "back_flare_hold"
    if blocker is not None:
        return block(blocked_status, blocker)
    if sets < 2:
        return block("not_applicable", "fewer_than_two_sets")
    # The core-derived top_set_would_apply fact (re-derived from raw
    # input in _prepare_document) is the eligibility authority,
    # mirroring core decide and the evaluator gate: false withholds
    # structure even for a taxonomy main lift, true applies even
    # without the flag, null (unknown) falls back to main_lift.
    would_apply = candidate.get("top_set_would_apply")
    outside_policy = (candidate.get("load_fact") or {}).get("kind") != "e1rm" or (
        not would_apply if would_apply is not None else not candidate.get("main_lift")
    )
    if outside_policy:
        return block(blocked_status, "outside_policy")
    if adjusted is None:
        return block(blocked_status, "no_usable_load")
    # No readiness raise (retired, DEC-READINESS-25). Top RIR sees
    # the final DUP scheme (issue #96): the slot's plan/fallback RIR
    # when DUP applies, else the session value; a supplied null
    # (configured RIR above the ceiling) withholds as outside policy.
    _name, reps_low, reps_high, fallback_used = _final_scheme(slot, candidate)
    dup = slot.get("dup") or {}
    resolved_top_rir = (
        dup.get("fallback_top_rir" if fallback_used else "top_rir")
        if _name is not None
        else constraint.get("top_rir")
    )
    if resolved_top_rir is None:
        return block(blocked_status, "outside_policy")
    rir_bump = int((reduction or {}).get("load_reduction", {}).get("rir_bump") or 0)
    if rir_bump > int(constraint["max_absorbed_rir_bump"]):
        return block(blocked_status, f"adjustment_rir_bump_{rir_bump}")
    top_rir = min(
        int(resolved_top_rir) + rir_bump, int(constraint["fallback_above_rir"])
    )
    increment = _num(candidate.get("load_increment_kg"))
    inc = increment if increment is not None and increment > 0 else UNKNOWN_INCREMENT_KG
    top_load = _round_down(_epley_load(adjusted, reps_low, top_rir), inc)
    backoff_load = _round_down(top_load * float(constraint["backoff_percent"]), inc)
    return {
        "status": "applied",
        "reason": None,
        "top_set": {
            "sets": 1,
            "reps_low": reps_low,
            "reps_high": reps_high,
            "rir": top_rir,
            "load_kg": top_load,
        },
        "back_offs": [
            {
                "sets": sets - 1,
                "reps_low": reps_low,
                "reps_high": reps_high,
                "rir": (
                    (reduction or {}).get("effective_rir")
                    if rir_bump > 0
                    else scheme.get("rir_low")
                ),
                "load_kg": backoff_load,
            }
        ],
    }


def _expected_warmups(
    slot: dict[str, Any],
    candidate: dict[str, Any],
    document: dict[str, Any],
    heaviest_load_kg: float | None,
) -> list[dict[str, Any]]:
    """Expected warm-up ramp: supplied percents of the heaviest group load."""
    settings = (document.get("settings") or {}).get("warmup") or {}
    if not settings.get("enabled"):
        return []
    if settings.get("apply_to_essential") and not slot.get("essential"):
        return []
    if heaviest_load_kg is None or heaviest_load_kg <= 0:
        return []
    increment = _num(candidate.get("load_increment_kg"))
    inc = increment if increment is not None and increment > 0 else UNKNOWN_INCREMENT_KG
    rungs: list[dict[str, Any]] = []
    for percent, reps in zip(settings.get("percents") or [], settings.get("reps") or [], strict=False):
        load = _round_down(heaviest_load_kg * float(percent), inc)
        if 0 < load < heaviest_load_kg:
            rungs.append({"load_kg": load, "reps": int(reps), "rir": "warm_up"})
    rungs.sort(key=lambda rung: rung["load_kg"])
    deduped: list[dict[str, Any]] = []
    for rung in rungs:
        if deduped and deduped[-1]["load_kg"] == rung["load_kg"]:
            continue
        deduped.append(rung)
    bar = float(settings.get("bar_kg") or 0.0)
    if bar > 0 and bar < heaviest_load_kg and (not deduped or bar < deduped[0]["load_kg"]):
        deduped.insert(
            0, {"load_kg": bar, "reps": int(settings["bar_reps"]), "rir": "warm_up"}
        )
    return deduped


def _deep_close(got: Any, want: Any, tol: float = 1e-9) -> bool:
    """Structural equality with float tolerance (trim outcomes)."""
    if isinstance(want, float):
        return _close(got, want, tol=tol)
    if isinstance(want, dict):
        return (
            isinstance(got, dict)
            and set(got) == set(want)
            and all(_deep_close(got[key], want[key], tol) for key in want)
        )
    if isinstance(want, list):
        return (
            isinstance(got, list)
            and len(got) == len(want)
            and all(_deep_close(g, w, tol) for g, w in zip(got, want, strict=True))
        )
    return got == want


def _band_factor(value: float | None, bands: list[dict[str, Any]]) -> float:
    if value is None:
        return 1.0
    for band in bands:
        if value <= float(band["max"]):
            return float(band["factor"])
    return float(bands[-1]["factor"]) if bands else 1.0


def _spinal_week(
    document: dict[str, Any], items: list[dict[str, Any]],
) -> dict[str, Any]:
    """Re-derive the scaled weekly spinal exposure (schema v27).

    Prior cost/mix from the prepared document plus one exposure per
    distinct counting exercise in `items`, base cost scaled by the
    supplied set/intensity band factors at planned Epley intensity.
    Judges both the minimum-session gate (pre-fit items) and the
    emitted session's `diagnostics.spinal_week` (final items)."""
    spinal = (document.get("trims") or {}).get("spinal") or {}
    by_exercise: dict[str, float] = {}
    mix: dict[str, int] = {}
    for row in spinal.get("prior_mix") or []:
        mix[str(row["exercise_id"])] = mix.get(str(row["exercise_id"]), 0) + int(
            row["exposures"]
        )
    for item in items:
        base = item["spinal_cost"]
        if base is not None and float(base) > 0:
            intensity = (
                1.0 / (1.0 + (item["reps_low"] + int(item["effective_rir"])) / 30.0)
                if item["effective_rir"] is not None
                else None
            )
            contribution = (
                float(base)
                * _band_factor(float(item["sets"]), spinal.get("set_factors") or [])
                * _band_factor(intensity, spinal.get("intensity_factors") or [])
            )
        else:
            contribution = 0.0
        by_exercise[item["exercise_id"]] = contribution
    for exercise_id, contribution in by_exercise.items():
        if contribution > 0:
            mix[exercise_id] = mix.get(exercise_id, 0) + 1
    return {
        "week": spinal.get("week"),
        "cost": float(spinal.get("prior_cost") or 0.0) + sum(by_exercise.values()),
        "cap": float(spinal.get("cap") or 0.0),
        "mix": [
            {"exercise_id": exercise_id, "exposures": mix[exercise_id]}
            for exercise_id in sorted(mix)
        ],
    }


def _trims(
    document: dict[str, Any],
    chosen: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
    reductions: list[dict[str, Any]],
    under_outcome: dict[str, Any],
) -> tuple[list[int], list[bool], list[list[str]], dict[str, Any], list[tuple[str, str]]]:
    """Re-derive exposure/MRV/spinal trims over the pre-trim winner.

    Restated from rust/README.md (schema v8): exposure first
    eligible accessory per high group within the supplied
    guardrails (under-MEV-touched skipped), MRV per landmark group
    in first-appearance order never below one set, spinal scaled
    weekly cost with cheapest-exposure removal while removal
    actually reduces the cost. Returns final sets, removed flags,
    rationale refs, the outcome document and warning pairs.
    """
    facts = document.get("trims") or {}
    sets = [int(row["sets"]) for row in reductions]
    removed = [False] * len(chosen)
    refs: list[list[str]] = [[] for _ in chosen]
    warnings: list[tuple[str, str]] = []

    exposure_facts = facts.get("exposure") or {}
    if not exposure_facts.get("enabled"):
        exposure: dict[str, Any] = {
            "enabled": False, "applied": False, "signal": None,
            "ratio": None, "abstain": [], "reason": None,
            "trimmed": [], "groups": [],
        }
    elif exposure_facts.get("signal") != "high":
        exposure = {
            "enabled": True, "applied": False,
            "signal": exposure_facts.get("signal"),
            "ratio": exposure_facts.get("ratio"),
            "abstain": list(exposure_facts.get("abstain") or []),
            "reason": None, "trimmed": [], "groups": [],
        }
    else:
        trimmed: list[str] = []
        trimmed_rows: list[tuple[str, int]] = []
        budget = int(exposure_facts["max_sets_per_session"])
        touched = set(under_outcome.get("exercise_ids") or [])
        for group in exposure_facts.get("groups") or []:
            if group.get("signal") != "high" or budget <= 0:
                continue
            for position, (slot, candidate, _entry) in enumerate(chosen):
                if budget <= 0:
                    break
                exercise_id = candidate.get("exercise_id")
                if (
                    slot.get("essential")
                    or exercise_id in touched
                    or exercise_id in trimmed
                    or candidate.get("volume_target_key") != group.get("group")
                    or sets[position] <= int(exposure_facts["floor_sets"])
                ):
                    continue
                take = min(
                    int(exposure_facts["max_sets_per_item"]),
                    sets[position] - int(exposure_facts["floor_sets"]),
                    budget,
                )
                if take <= 0:
                    continue
                sets[position] -= take
                refs[position].append("MOD-EXP-001")
                trimmed.append(str(exercise_id))
                trimmed_rows.append((str(exercise_id), take))
                budget -= take
                break
        if not trimmed:
            exposure = {
                "enabled": True, "applied": False, "signal": "high",
                "ratio": exposure_facts.get("ratio"), "abstain": [],
                "reason": "no_eligible_accessory", "trimmed": [],
                "groups": exposure_facts.get("groups") or [],
            }
        else:
            warnings.append((
                "exposure_trim",
                f"MOD-EXP-001: exposure ratio "
                f"{float(exposure_facts.get('ratio') or 0.0):.2f} is high; trimmed "
                + ", ".join(f"{eid} -{take}" for eid, take in trimmed_rows),
            ))
            exposure = {
                "enabled": True, "applied": True, "signal": "high",
                "ratio": exposure_facts.get("ratio"), "abstain": [],
                "reason": None, "trimmed": trimmed,
                "groups": exposure_facts.get("groups") or [],
            }

    mrv_facts = facts.get("mrv") or {}
    if not mrv_facts.get("enabled"):
        mrv: dict[str, Any] = {
            "applied": False, "reason": "cap_disabled",
            "reductions": [], "warning_count": 0,
        }
    else:
        group_facts = {
            str(row.get("group")): row for row in mrv_facts.get("groups") or []
        }
        group_order: list[str] = []
        for _slot, candidate, _entry in chosen:
            key = candidate.get("volume_target_key")
            if key in group_facts and key not in group_order:
                group_order.append(str(key))
        reductions_rows: list[dict[str, Any]] = []
        changed = False
        cap_warnings: list[tuple[str, str]] = []
        for key in group_order:
            fact = group_facts[key]
            indexes = [
                position
                for position, (_slot, candidate, _entry) in enumerate(chosen)
                if candidate.get("volume_target_key") == key
            ]
            total = int(fact.get("prior_sets") or 0) + sum(
                sets[position] for position in indexes
            )
            cap = int(fact["mrv"])
            if total <= cap:
                continue
            for position in indexes:
                slot, candidate, _entry = chosen[position]
                if slot.get("essential") or total <= cap:
                    continue
                cut = min(sets[position] - 1, total - cap)
                if cut > 0:
                    sets[position] -= cut
                    refs[position].append("MOD-VOL-001")
                    reductions_rows.append({
                        "exercise_id": candidate.get("exercise_id"),
                        "sets_removed": cut,
                    })
                    changed = True
                    total -= cut
            if total > cap:
                cap_warnings.append((
                    "volume_cap_over_mrv",
                    f"volume: {key} would reach {total} hard sets in 7 days, "
                    f"above MRV {cap}; no non-essential sets left to trim",
                ))
        if changed:
            cap_warnings.append((
                "volume_cap",
                "MOD-VOL-001: trimmed non-essential sets to stay at or "
                "below the configured MRV",
            ))
        warnings.extend(cap_warnings)
        mrv = {
            "applied": changed, "reason": None,
            "reductions": reductions_rows,
            "warning_count": len(cap_warnings),
        }

    spinal_facts = facts.get("spinal") or {}

    def contribution(position: int) -> float:
        slot, candidate, _entry = chosen[position]
        base = candidate.get("spinal_cost")
        if base is None or float(base) <= 0:
            return 0.0
        reps_low = _final_scheme(slot, candidate)[1]
        rir = reductions[position]["effective_rir"]
        intensity = (
            1.0 / (1.0 + (reps_low + int(rir)) / 30.0) if rir is not None else None
        )
        return (
            float(base)
            * _band_factor(float(sets[position]), spinal_facts.get("set_factors") or [])
            * _band_factor(intensity, spinal_facts.get("intensity_factors") or [])
        )

    def week_cost(kept: list[bool]) -> float:
        by_exercise: dict[str, float] = {}
        for position, (_slot, candidate, _entry) in enumerate(chosen):
            if kept[position]:
                by_exercise[str(candidate.get("exercise_id"))] = contribution(position)
        return float(spinal_facts.get("prior_cost") or 0.0) + sum(
            by_exercise[key] for key in sorted(by_exercise)
        )

    cap = float(spinal_facts.get("cap") or 0.0)
    cost = week_cost([True] * len(chosen))
    base_outcome: dict[str, Any] = {
        "applied": False,
        "week": spinal_facts.get("week"),
        "cost": cost,
        "cap": cap,
        "reason": None,
        "removed": [],
        "removed_slots": [],
        "cost_before": None,
        "cost_after": None,
    }
    if cost <= cap:
        spinal = base_outcome
    else:
        candidates = sorted(
            (
                (float(candidate["spinal_cost"]), -sets[position], position)
                for position, (slot, candidate, _entry) in enumerate(chosen)
                if not slot.get("essential")
                and candidate.get("spinal_cost") is not None
                and float(candidate["spinal_cost"]) > 0
            ),
            key=lambda row: (row[0], row[1], row[2]),
        )
        if not candidates:
            spinal = {**base_outcome, "reason": "no_non_essential_spinal_work"}
        else:
            kept = [True] * len(chosen)
            removed_ids: list[str] = []
            removed_slots: list[dict[str, Any]] = []
            current = cost
            for _cost, _neg_sets, position in candidates:
                if current <= cap:
                    break
                trial = list(kept)
                trial[position] = False
                trial_cost = week_cost(trial)
                if trial_cost < current:
                    kept = trial
                    removed[position] = True
                    slot, candidate, _entry = chosen[position]
                    removed_ids.append(str(candidate.get("exercise_id")))
                    removed_slots.append({
                        "slot_id": slot["id"],
                        "exercise_id": candidate.get("exercise_id"),
                    })
                    current = trial_cost
            if not removed_ids:
                spinal = {**base_outcome, "reason": "essential_overage"}
            else:
                warnings.append((
                    "spinal_trim",
                    f"MOD-SPINE-001: removed {', '.join(removed_ids)} to keep "
                    f"the week within the spinal cap (cost {cost:g} -> "
                    f"{current:g}, cap {cap:g})",
                ))
                spinal = {
                    "applied": True,
                    "week": spinal_facts.get("week"),
                    "cost": None,
                    "cap": cap,
                    "reason": None,
                    "removed": removed_ids,
                    "removed_slots": removed_slots,
                    "cost_before": cost,
                    "cost_after": current,
                }
    outcome = {"exposure": exposure, "mrv": mrv, "spinal": spinal}
    return sets, removed, refs, outcome, warnings


def _classify_fit_load(
    document: dict[str, Any],
    slot: dict[str, Any],
    candidate: dict[str, Any],
    reduction: dict[str, Any],
    expected: dict[str, Any],
) -> tuple[str, float | None, str | None]:
    """(load class, summary load, unknown reason) restated from README.

    Classes: ``positive``, ``bodyweight_total_zero``, ``zero``,
    ``unknown`` — judged from the core-known load (schema v15:
    every shape's load is core-decided, so a known load always
    carries its value).
    """
    exercise_id = candidate.get("exercise_id")
    dose = reduction["dose"]
    if dose is not None:
        if dose.get("kind") == "added_kg":
            return "positive", _dose_load_kg(dose), None
        return "bodyweight_total_zero", 0.0, None
    load = expected["load_kg"]
    if load is not None and load > 0:
        return "positive", load, None
    if load is not None:
        if candidate.get("bodyweight"):
            return "bodyweight_total_zero", 0.0, None
        return "zero", 0.0, None
    reason = (candidate.get("load_fact") or {}).get("unknown_reason")
    if reason == "power_quality_stop_no_load_target":
        text = f"{exercise_id}: power work is bodyweight/implement-only"
    elif reason == "bodyweight_source_mismatch":
        text = f"{exercise_id}: bodyweight load_source on a non-bodyweight exercise"
    elif reason == "no_working_history":
        text = f"no working history for {exercise_id}"
    else:
        window = (document.get("session_fit") or {}).get("e1rm_window_days")
        text = (
            f"no usable e1RM for {exercise_id} in the last {window} days, "
            "and no earlier working load"
        )
    return "unknown", None, text


def _injury_load_active(
    document: dict[str, Any],
    items: list[dict[str, Any]],
    chosen: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
) -> bool:
    """Whether the injury-preference regional load is active on the final sets.

    Mirrors the core's `injury_load_for_sets`: per active region, the
    weighted demand over exercises linked to that region, normalised
    by total working sets, maximum over regions > 0. Unknown demand
    reads the supplied neutral level value; a missing neutral value
    yields no signal, never a compiled substitute.
    """
    settings = (document.get("settings") or {}).get("injury_preference") or {}
    regions = settings.get("active_regions") or []
    if not settings.get("enabled") or not regions:
        return False
    total_sets = sum(max(0, int(item.get("sets") or 0)) for item in items)
    if total_sets <= 0:
        return False
    levels = settings.get("level_values") or {}
    if "unknown" not in levels:
        return False
    candidates = {item["position"]: chosen[item["position"]][1] for item in items}
    region_weights = settings.get("region_weights") or {}
    for region in regions:
        weights = region_weights.get(region) or {}
        weight_total = sum(float(weight) for weight in weights.values())
        if weight_total <= 0:
            continue
        weighted = 0.0
        for item in items:
            sets = max(0, int(item.get("sets") or 0))
            if sets == 0:
                continue
            candidate = candidates[item["position"]]
            if region not in (candidate.get("injury_regions") or []):
                continue
            demands = candidate.get("demands") or {}
            score = 0.0
            for dimension, weight in weights.items():
                level = str(demands.get(dimension, "unknown"))
                if level not in ("unknown", "low", "moderate", "high"):
                    level = "unknown"
                score += float(weight) * float(levels.get(level, levels["unknown"]))
            weighted += sets * (score / weight_total)
        if min(1.0, max(0.0, weighted / total_sets)) > 0:
            return True
    return False


def _session_fit(
    document: dict[str, Any],
    chosen: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
    reductions: list[dict[str, Any]],
    expected_loads: list[dict[str, Any]],
    trim_sets: list[int],
    trim_removed: list[bool],
) -> tuple[dict[int, dict[str, Any]], dict[str, Any], list[tuple[str, str]]]:
    """Re-derive technique/minimum/time fit over the post-trim winner.

    Restated from rust/README.md (schema v9): technique compares
    against the cumulative automatic factor and floors RIR (groups
    scale together, summary follows back-offs); minimum refuses a
    non-executable session, then exercise-by-exercise accessory
    trimming in reverse order (sets concentrated on one exercise
    to zero/gone, then the next; accessory floor bounds only the
    last kept item), then the essential floor; time fit trims
    accessory sets,
    accessory exercises (never the last item), essential sets.
    Returns final per-position state, the three outcomes and the
    warning pairs.
    """
    facts = document.get("session_fit") or {}
    cfg = facts.get("config") or {}
    items: list[dict[str, Any]] = []
    for position, (slot, candidate, _entry) in enumerate(chosen):
        if trim_removed[position]:
            continue
        reduction = reductions[position]
        expected = expected_loads[position]
        load_class, summary_load, unknown_reason = _classify_fit_load(
            document, slot, candidate, reduction, expected
        )
        top = _expected_top_set(
            slot,
            candidate,
            document,
            expected["adjusted_e1rm_kg"],
            effective_sets=trim_sets[position],
            reduction=reduction,
        )
        # Deep-copy the expected block: technique/resize mutate it.
        top = (
            {
                **top,
                "top_set": dict(top["top_set"]) if top.get("top_set") else None,
                "back_offs": [dict(group) for group in top.get("back_offs") or []],
            }
            if top is not None
            else None
        )
        summary_rir = expected["effective_rir"]
        if top and top.get("status") == "applied" and top.get("top_set"):
            summary_group = (top.get("back_offs") or [top["top_set"]])[-1]
            if summary_group.get("rir") is not None:
                summary_rir = summary_group["rir"]
        items.append(
            {
                "position": position,
                "slot_id": slot["id"],
                "exercise_id": candidate.get("exercise_id"),
                "essential": bool(slot.get("essential")),
                "pattern": candidate.get("pattern"),
                "power": bool(slot["scheme"].get("power"))
                or slot["scheme"].get("rir_low") is None,
                "sets": trim_sets[position],
                "rest_seconds": slot["scheme"].get("rest_seconds"),
                "reps_low": _final_scheme(slot, candidate)[1],
                "effective_rir": summary_rir,
                "load_class": load_class,
                "load_kg": summary_load,
                "unknown_reason": unknown_reason,
                "cumulative_factor": reduction["cumulative_factor"],
                "rounding_increment_kg": float(
                    candidate.get("rounding_increment_kg") or 0.0
                ),
                "top_set": top,
                "warmup_count": 0,
                "spinal_cost": candidate.get("spinal_cost"),
                "direct_erector": bool(candidate.get("direct_erector")),
                "primary_compound": bool(candidate.get("primary_compound")),
                "rir_window": candidate.get("rir_window"),
                "dose": reduction["dose"],
                "technique_ratio": 1.0,
                "technique_factor": None,
                "refs": [],
                "kept": True,
            }
        )

    def estimate() -> float:
        total = 0.0
        for item in items:
            if not item["kept"]:
                continue
            total += item["sets"] * (
                float(cfg.get("set_seconds") or 0)
                + float(item["rest_seconds"] or 0)
            )
            total += item["warmup_count"] * float(cfg.get("warmup_set_seconds") or 0)
        return round(total / 60.0, 1)

    warnings: list[tuple[str, str]] = []

    # --- Technique throttle (MOD-TECH-001) ---
    technique_facts = facts.get("technique") or {}
    technique_outcome: dict[str, Any] | None = None
    if technique_facts.get("requested"):
        include_main = bool(technique_facts.get("include_main"))
        patterns = technique_facts.get("patterns")

        def scoped(item: dict[str, Any]) -> bool:
            if patterns is None:
                return bool(item["essential"])
            return item["pattern"] in patterns or (
                include_main and bool(item["essential"])
            )

        if not any(scoped(item) for item in items):
            if patterns is None:
                reason = "no main-lift item to throttle"
            elif len(patterns) == 1:
                reason = (
                    "no exercise in this session matches pattern "
                    f"{patterns[0]!r}"
                )
            else:
                reason = (
                    "no exercise in this session matches patterns "
                    f"{sorted(patterns)!r}"
                )
            technique_outcome = {
                "requested": True,
                "applied": False,
                "status": "no_match",
                "reason": reason,
                "pattern": technique_facts.get("pattern_note"),
                "load_multiplier": technique_facts.get("load_multiplier"),
                "rir_floor": technique_facts.get("rir_floor"),
                "changed": [],
                "load_not_reducible": [],
            }
            warnings.append(
                ("technique_throttle", f"MOD-TECH-001 not applied: {reason}")
            )
        else:
            multiplier = float(technique_facts["load_multiplier"])
            floor = int(technique_facts["rir_floor"])
            cap = int(technique_facts["rir_cap"])
            changed: list[str] = []
            capped: list[str] = []
            floored: list[str] = []
            not_reducible: list[str] = []
            for item in items:
                if not scoped(item):
                    continue
                if item["power"] or item["effective_rir"] is None:
                    continue
                prior_rir = item["effective_rir"]
                rir = min(cap, max(int(prior_rir), floor))
                prior_load = item["load_kg"]
                new_load = prior_load
                applied = 1.0
                target_factor = None
                if item["load_class"] == "positive":
                    target = min(item["cumulative_factor"], multiplier)
                    applied = (
                        target / item["cumulative_factor"]
                        if item["cumulative_factor"] > 0
                        else 1.0
                    )
                    if applied < 1.0 - 1e-9:
                        target_factor = target
                        if prior_load is not None:
                            new_load = _round_down(
                                prior_load * applied,
                                item["rounding_increment_kg"],
                            )
                else:
                    not_reducible.append(item["exercise_id"])
                group_load_changed = False
                group_rir_changed = False
                top = item["top_set"]
                if top and top.get("status") == "applied" and top.get("top_set"):
                    groups = [top["top_set"], *(top.get("back_offs") or [])]
                    for group in groups:
                        load = group.get("load_kg")
                        if (
                            load is not None
                            and load > 0
                            and item["load_class"] != "bodyweight_total_zero"
                            and applied < 1.0 - 1e-9
                        ):
                            candidate_load = _round_down(
                                load * applied, item["rounding_increment_kg"]
                            )
                            if abs(candidate_load - load) > 1e-9:
                                group["load_kg"] = candidate_load
                                group_load_changed = True
                        if group.get("rir") is not None:
                            candidate_rir = min(cap, max(int(group["rir"]), floor))
                            if candidate_rir != group["rir"]:
                                group["rir"] = candidate_rir
                                group_rir_changed = True
                    summary = (top.get("back_offs") or [top["top_set"]])[-1]
                    new_load = summary.get("load_kg")
                    if summary.get("rir") is not None:
                        rir = summary["rir"]
                supplied_capped = (
                    item["load_class"] == "positive"
                    and prior_load is None
                    and applied < 1.0 - 1e-9
                )
                load_changed = (
                    group_load_changed
                    or supplied_capped
                    or (
                        new_load is not None
                        and prior_load is not None
                        and abs(new_load - prior_load) > 1e-9
                    )
                )
                if load_changed:
                    capped.append(item["exercise_id"])
                if group_rir_changed or rir != prior_rir:
                    floored.append(item["exercise_id"])
                if (
                    not load_changed
                    and rir == prior_rir
                    and not group_load_changed
                    and not group_rir_changed
                ):
                    continue
                changed.append(item["exercise_id"])
                item["load_kg"] = new_load
                item["effective_rir"] = rir
                item["technique_ratio"] = applied
                if target_factor is not None:
                    item["technique_factor"] = target_factor
                    dose = item["dose"]
                    if dose is not None and dose.get("kind") == "added_kg":
                        item["dose"] = {
                            "kind": "added_kg",
                            "kg": _round_down(
                                float(dose["kg"]) * applied,
                                item["rounding_increment_kg"],
                            ),
                        }
                item["refs"].append("MOD-TECH-001")
            if changed:
                pieces = []
                if capped:
                    pieces.append(
                        f"load capped at {multiplier:.2f} on " + ", ".join(capped)
                    )
                if floored:
                    pieces.append(f"RIR floor {floor} on " + ", ".join(floored))
                if not_reducible:
                    pieces.append(
                        "load not reducible on " + ", ".join(not_reducible)
                    )
                status, reason = "applied", "; ".join(pieces)
            elif not_reducible:
                status = "not_applicable"
                reason = (
                    "load not reducible and RIR already at or above the floor on "
                    + ", ".join(not_reducible)
                )
            else:
                status = "already_reduced"
                reason = (
                    f"already at or below the {multiplier:.2f} load factor "
                    "and RIR floor"
                )
            technique_outcome = {
                "requested": True,
                "applied": bool(changed),
                "status": status,
                "reason": reason,
                "pattern": technique_facts.get("pattern_note"),
                "load_multiplier": technique_facts.get("load_multiplier"),
                "rir_floor": technique_facts.get("rir_floor"),
                "changed": changed,
                "load_not_reducible": not_reducible,
            }
            warnings.append(
                (
                    "technique_throttle",
                    f"MOD-TECH-001: user-declared technique throttle; {reason}; "
                    "this session only"
                    if changed
                    else f"MOD-TECH-001 not applied: {reason}",
                )
            )

    # Warm-up counts from the throttled heaviest load.
    for item in items:
        slot, candidate, _entry = chosen[item["position"]]
        heaviest = None
        top = item["top_set"]
        if top and isinstance(top.get("top_set"), dict):
            heaviest = _num(top["top_set"].get("load_kg"))
        if heaviest is None:
            heaviest = _num(item["load_kg"])
        item["warmups"] = _expected_warmups(slot, candidate, document, heaviest)
        item["warmup_count"] = len(item["warmups"])

    # --- Minimum session (MOD-MIN-001) ---
    minimum_facts = facts.get("minimum") or {}
    minimum_outcome: dict[str, Any] | None = None
    if minimum_facts.get("requested"):
        target = int(minimum_facts["target_minutes"])
        include_main = bool(minimum_facts.get("include_main"))
        accessories_only = bool(minimum_facts.get("accessories_only"))
        issues: list[str] = []
        for item in items:
            if item["load_class"] == "unknown":
                issues.append(
                    f"NO_LOAD:{item['exercise_id']}:{item['unknown_reason']}"
                )
                continue
            if item["load_class"] == "bodyweight_total_zero":
                continue
            if item["load_class"] == "zero":
                issues.append(f"LOAD_NOT_POSITIVE:{item['exercise_id']}:0.0")
            load = item["load_kg"]
            increment = item["rounding_increment_kg"]
            if load is not None and load > 0 and increment > 0:
                remainder = load % increment
                if remainder > 1e-9 and (increment - remainder) > 1e-9:
                    issues.append(
                        f"LOAD_NOT_EXECUTABLE:{item['exercise_id']}:{load} "
                        f"is not a multiple of {increment}"
                    )
            if item["direct_erector"] and (document.get("session") or {}).get(
                "hinge_day"
            ):
                issues.append(f"ERECTOR_ON_HINGE_DAY:{item['exercise_id']}")
            window = item["rir_window"]
            if (
                item["primary_compound"]
                and not item["power"]
                and item["effective_rir"] is not None
                and window
                and not int(window["min"]) <= int(item["effective_rir"]) <= int(window["max"])
            ):
                issues.append(
                    f"RIR_OUTSIDE_WINDOW:{item['exercise_id']}:"
                    f"{item['effective_rir']} not in {window['min']}-{window['max']}"
                )
        week = _spinal_week(document, items)
        if week["cost"] > week["cap"]:
            composition = ", ".join(
                f"{row['exercise_id']} x{row['exposures']}" for row in week["mix"]
            )
            issues.append(
                f"SPINAL_CAP:{week['week']}:cost {week['cost']:g} exceeds cap "
                f"{week['cap']:g}" + (f" ({composition})" if composition else "")
            )
        if issues and not (accessories_only and estimate() <= target):
            reason = "prescription is not executable: " + "; ".join(issues)
            minimum_outcome = {
                "requested": True,
                "applied": False,
                "status": "unavailable",
                "reason": reason,
                "target_minutes": target,
                "include_main": include_main,
                "accessories_only": accessories_only,
                "before_minutes": None,
                "after_minutes": None,
                "removed_sets": None,
                "removed_exercises": None,
                "removed_slots": [],
            }
            warnings.append(
                ("minimum_session", f"MOD-MIN-001 not applied: {reason}")
            )
        else:
            before = estimate()
            if before <= target:
                reason = f"estimated {before:g} min is already within {target} min"
                minimum_outcome = {
                    "requested": True,
                    "applied": False,
                    "status": "already_short",
                    "reason": reason,
                    "target_minutes": target,
                    "include_main": include_main,
                    "accessories_only": accessories_only,
                    "before_minutes": before,
                    "after_minutes": before,
                    "removed_sets": 0,
                    "removed_exercises": [],
                    "removed_slots": [],
                }
                # Explicit accessory-only shape already fits: the
                # requested shape applied, no warning (schema v24).
                if not accessories_only:
                    warnings.append(
                        (
                            "minimum_session",
                            f"MOD-MIN-001 not applied: already_short; {reason}",
                        )
                    )
            else:
                removed_sets = 0
                removed_exercises: list[str] = []
                removed_slots: list[dict[str, Any]] = []
                accessory_floor = int(cfg["accessory_floor_sets"])
                main_floor = int(cfg["main_lift_floor_sets"])
                # Exercise by exercise, reverse order: concentrate
                # the cut on one exercise at a time to zero/gone,
                # then the next; never round-robin thinning. The
                # accessory floor bounds only the last kept item.
                for item in reversed(items):
                    if not item["kept"] or item["essential"]:
                        continue
                    while item["sets"] > 0 and estimate() > target:
                        remaining = sum(1 for row in items if row["kept"])
                        if remaining <= 1 and item["sets"] <= accessory_floor:
                            break
                        item["sets"] -= 1
                        removed_sets += 1
                        if item["sets"] == 0:
                            removed_exercises.append(item["exercise_id"])
                            removed_slots.append(
                                {
                                    "slot_id": item["slot_id"],
                                    "exercise_id": item["exercise_id"],
                                }
                            )
                            item["kept"] = False
                        elif "MOD-MIN-001" not in item["refs"]:
                            item["refs"].append("MOD-MIN-001")
                    if estimate() <= target:
                        break
                if include_main and estimate() > target:
                    for item in reversed(items):
                        if not item["kept"] or not item["essential"]:
                            continue
                        if item["sets"] > main_floor:
                            removed_sets += item["sets"] - main_floor
                            item["sets"] = main_floor
                            item["refs"].append("MOD-MIN-001")
                            if estimate() <= target:
                                break
                after = estimate()
                if after > target:
                    status = "partial"
                    reason = (
                        f"floors reached at an estimated {after:g} min; "
                        f"target {target} min"
                    )
                else:
                    status = "applied"
                    reason = (
                        f"estimated {before:g} -> {after:g} min; "
                        f"target {target} min"
                    )
                applied = bool(removed_sets or removed_exercises)
                minimum_outcome = {
                    "requested": True,
                    "applied": applied,
                    "status": status,
                    "reason": reason,
                    "target_minutes": target,
                    "include_main": include_main,
                    "accessories_only": accessories_only,
                    "before_minutes": before,
                    "after_minutes": after,
                    "removed_sets": removed_sets,
                    "removed_exercises": removed_exercises,
                    "removed_slots": removed_slots,
                }
                warnings.append(
                    (
                        "minimum_session",
                        f"MOD-MIN-001: {status}; {reason}; load and RIR unchanged"
                        if applied
                        else f"MOD-MIN-001 not applied: {status}; {reason}",
                    )
                )

    # --- Time fit (MOD-TIME-001) ---
    time_facts = facts.get("time_fit") or {}
    time_outcome: dict[str, Any] | None = None
    if time_facts.get("enabled"):
        target = int(time_facts["target_minutes"])
        before = estimate()

        def time_note(
            status: str,
            reason: str,
            after: float,
            applied: bool,
            trimmed_accessory: int,
            trimmed_essential: int,
            removed_exercises: list[str],
            removed_slots: list[dict[str, Any]],
        ) -> dict[str, Any]:
            return {
                "target_minutes": target,
                "before_minutes": before,
                "after_minutes": after,
                "applied": applied,
                "target_met": after <= target,
                "status": status,
                "reason": reason,
                "removed_sets": trimmed_accessory + trimmed_essential,
                "trimmed_accessory_sets": trimmed_accessory,
                "trimmed_essential_sets": trimmed_essential,
                "removed_exercises": removed_exercises,
                "removed_slots": removed_slots,
                "main_lifts_preserved": True,
                "main_lift_sets_reduced": bool(trimmed_essential),
            }

        if before <= target:
            reason = f"estimated {before:g} min is already within {target} min"
            time_outcome = time_note(
                "already_within", reason, before, False, 0, 0, [], []
            )
        else:
            accessory_floor = int(cfg["accessory_floor_sets"])
            main_floor = int(cfg["main_lift_floor_sets"])
            trimmed_accessory = 0
            trimmed_essential = 0
            removed_exercises = []
            removed_slots = []
            for item in reversed(items):
                if estimate() <= target:
                    break
                if not item["kept"] or item["essential"]:
                    continue
                while item["sets"] > accessory_floor and estimate() > target:
                    item["sets"] -= 1
                    trimmed_accessory += 1
                    if "MOD-TIME-001" not in item["refs"]:
                        item["refs"].append("MOD-TIME-001")
            for item in reversed(items):
                if estimate() <= target:
                    break
                remaining = sum(1 for row in items if row["kept"])
                if item["kept"] and not item["essential"] and remaining > 1:
                    removed_exercises.append(item["exercise_id"])
                    removed_slots.append(
                        {
                            "slot_id": item["slot_id"],
                            "exercise_id": item["exercise_id"],
                        }
                    )
                    trimmed_accessory += item["sets"]
                    item["kept"] = False
            for item in reversed(items):
                if estimate() <= target:
                    break
                if not item["kept"] or not item["essential"]:
                    continue
                while item["sets"] > main_floor and estimate() > target:
                    item["sets"] -= 1
                    trimmed_essential += 1
                    if "MOD-TIME-001" not in item["refs"]:
                        item["refs"].append("MOD-TIME-001")
            after = estimate()
            if after <= target:
                status = "applied"
                reason = (
                    f"estimated {before:g} -> {after:g} min; target {target} min"
                )
                removed = []
                if trimmed_accessory:
                    removed.append(f"{trimmed_accessory} accessory set(s)")
                if trimmed_essential:
                    removed.append(f"{trimmed_essential} main-lift set(s)")
                if removed_exercises:
                    removed.append("removed " + ", ".join(removed_exercises))
                message = (
                    f"MOD-TIME-001: {reason}; "
                    + ("removed " + " and ".join(removed) + "; " if removed else "")
                    + "load and RIR unchanged"
                )
            else:
                status = "partial"
                reason = (
                    f"floors reached at an estimated {after:g} min; "
                    f"target {target} min"
                )
                message = (
                    f"MOD-TIME-001: {reason}; main lifts preserved, every set "
                    "left is at its floor; load and RIR unchanged"
                )
            time_outcome = time_note(
                status,
                reason,
                after,
                True,
                trimmed_accessory,
                trimmed_essential,
                removed_exercises,
                removed_slots,
            )
            warnings.append(("time_fit", message))

    # --- Top-set group resize after the fit cuts ---
    protect = bool(facts.get("protect_top_set"))
    for item in items:
        top = item["top_set"]
        if not top or top.get("status") != "applied" or not top.get("top_set"):
            continue
        if item["sets"] < 2:
            if not protect:
                item["top_set"] = {
                    "status": "fallback",
                    "reason": "fewer_than_two_sets",
                    "top_set": None,
                    "back_offs": [],
                }
                continue
            group = top["top_set"]
            if item["load_kg"] != group.get("load_kg") or item[
                "effective_rir"
            ] != group.get("rir"):
                warnings.append(
                    (
                        "top_set_resize",
                        f"top set for {item['exercise_id']}: only one set "
                        "remains; kept the top set",
                    )
                )
            item["sets"] = 1
            item["load_kg"] = group.get("load_kg")
            item["effective_rir"] = group.get("rir")
            top["back_offs"] = []
        elif top.get("back_offs"):
            top["back_offs"][-1]["sets"] = item["sets"] - 1

    # Injury-preference safety override (issue #105): the core
    # rewrites an outside-policy top set to fallback/safety_override
    # after the final fit, under either intent, when the final injury
    # load is active and the primary lift is not top-set eligible
    # (RESOLVER-ALGORITHM.md §8.2, DEC-RESOLVER-40). Other blockers
    # keep their existing statuses.
    if _injury_load_active(document, items, chosen):
        for item in items:
            top = item.get("top_set")
            if not top or top.get("reason") != "outside_policy":
                continue
            candidate = chosen[item["position"]][1]
            if candidate.get("top_set_lift_ineligible"):
                item["top_set"] = {
                    **top,
                    "status": "fallback",
                    "reason": "safety_override",
                }

    return (
        {item["position"]: item for item in items},
        {
            "technique": technique_outcome,
            "minimum": minimum_outcome,
            "time_fit": time_outcome,
        },
        warnings,
    )


def _accessory_plan(
    document: dict[str, Any], eligibility: dict[str, Any]
) -> dict[str, Any] | None:
    """Accessory-only rescue trigger, re-derived (schema v15).

    Triggered when the rescue is enabled and a main-role unit
    (slot or choose-one group, template order) has no eligible
    candidate. The effective target is the requested minimum target, else the
    minimum-session YAML default, capped by the required time target.
    """
    fit = document.get("session_fit") or {}
    if not fit.get("accessory_fallback_enabled"):
        return None
    slots = document.get("slots") or []
    slot_by_id = {slot["id"]: slot for slot in slots}
    grouped: dict[str, dict[str, Any]] = {}
    for group in document.get("choose_one_groups") or []:
        for slot_id in group.get("slot_ids") or []:
            grouped[slot_id] = group
    units: list[tuple[str, list[dict[str, Any]]]] = []
    emitted_groups: set[str] = set()
    for slot in slots:
        group = grouped.get(slot["id"])
        if group is None:
            units.append((slot["id"], [slot]))
        elif group["id"] not in emitted_groups:
            emitted_groups.add(group["id"])
            units.append(
                (
                    group["id"],
                    [
                        slot_by_id[slot_id]
                        for slot_id in group.get("slot_ids") or []
                        if slot_id in slot_by_id
                    ],
                )
            )
    main_unit = next(
        (
            unit_id
            for unit_id, alternatives in units
            if any(slot.get("role") == "main" for slot in alternatives)
            and not any(_eligible(slot, eligibility) for slot in alternatives)
        ),
        None,
    )
    if main_unit is None:
        return None
    cfg = fit.get("config") or {}
    # No separate fallback length: smallest minimum-session target
    # (or the requested minimum target), capped by time fit below.
    target = min(cfg.get("targets_minutes") or [cfg.get("default_target_minutes") or 0])
    minimum = fit.get("minimum") or {}
    if minimum.get("requested") and minimum.get("target_minutes") is not None:
        target = int(minimum["target_minutes"])
    time_fit = fit.get("time_fit") or {}
    if time_fit.get("enabled"):
        target = min(target, int(time_fit.get("target_minutes") or target))
    return {
        "main_slot_id": main_unit,
        "omitted_essential_slot_ids": [
            slot["id"] for slot in slots if slot.get("essential")
        ],
        "target_minutes": target,
    }


def _accessory_outcome(
    plan: dict[str, Any] | None, status: str
) -> dict[str, Any]:
    if plan is None:
        return {
            "applied": False,
            "status": "not_applied",
            "main_slot_id": None,
            "omitted_essential_slot_ids": [],
            "target_minutes": 0,
            "before_minutes": 0.0,
            "after_minutes": 0.0,
            "added_sets": 0,
            "capped_sets": 0,
            "filled": [],
        }
    return {
        "applied": True,
        "status": status,
        "main_slot_id": plan["main_slot_id"],
        "omitted_essential_slot_ids": list(plan["omitted_essential_slot_ids"]),
        "target_minutes": plan["target_minutes"],
        "before_minutes": 0.0,
        "after_minutes": 0.0,
        "added_sets": 0,
        "capped_sets": 0,
        "filled": [],
    }


def _accessory_warning(
    document: dict[str, Any], plan: dict[str, Any]
) -> tuple[str, str]:
    session_type = (document.get("session") or {}).get("session_type")
    return (
        "accessory_only_fallback",
        "accessory-only session: no eligible main lift for the "
        f"requested {session_type} session; essential slot(s) "
        f"{', '.join(plan['omitted_essential_slot_ids'])} omitted, "
        f"accessory sets fill toward {plan['target_minutes']} "
        "minutes within caps",
    )


def _round1(value: float) -> float:
    # One-decimal half-even, as the core's format-then-parse.
    return round(value, 1)


def _accessory_fill(
    document: dict[str, Any],
    plan: dict[str, Any],
    chosen: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]],
    under_added: list[int],
) -> tuple[list[int], list[int], list[int], dict[str, Any]]:
    """Fill/cap re-derivation, restated from rust/README.md.

    Cap every winning slot at the per-slot accessory cap, then
    round-robin accessory-role non-power slots while the estimate
    stays under target and the volume band high (per group and
    total), MRV landmark and scaled spinal caps hold.
    """
    fit = document.get("session_fit") or {}
    cfg = fit.get("config") or {}
    cap = int(cfg.get("accessory_max_sets") or 0)
    sets = [
        int(slot["scheme"]["sets"]) + under_added[position]
        for position, (slot, _candidate, _entry) in enumerate(chosen)
    ]
    capped = [max(0, value - cap) for value in sets]
    sets = [min(value, cap) for value in sets]

    def estimate(values: list[int]) -> float:
        total = sum(
            count
            * (
                float(cfg.get("set_seconds") or 0)
                + float(slot["scheme"].get("rest_seconds") or 0)
            )
            for (slot, _c, _e), count in zip(chosen, values, strict=True)
        )
        return _round1(total / 60.0)

    def group_sets(values: list[int], group: str) -> float:
        return float(
            sum(
                count
                for (_slot, candidate, _e), count in zip(chosen, values, strict=True)
                if candidate.get("volume_target_key") == group
            )
        )

    spinal = (document.get("constraints") or {}).get("spinal") or {}

    def spinal_ok(values: list[int]) -> bool:
        by_exercise: dict[str, list[Any]] = {}
        for (slot, candidate, _e), count in zip(chosen, values, strict=True):
            cost = candidate.get("spinal_cost")
            if cost is None:
                return False
            intensity = (candidate.get("exposure") or {}).get("intensity")
            if intensity is None and slot["scheme"].get("rir_low") is not None:
                reps_low = _final_scheme(slot, candidate)[1]
                intensity = 1.0 / (
                    1.0 + (reps_low + slot["scheme"]["rir_low"]) / 30.0
                )
            entry = by_exercise.setdefault(
                candidate["exercise_id"], [float(cost), 0, None]
            )
            entry[1] += count
            if intensity is not None:
                entry[2] = intensity if entry[2] is None else max(entry[2], intensity)
        total = float(spinal.get("spent") or 0.0) + sum(
            base
            * _band_factor(float(count), spinal.get("set_factors") or [])
            * _band_factor(intensity, spinal.get("intensity_factors") or [])
            for base, count, intensity in by_exercise.values()
        )
        return total <= float(spinal.get("cap") or 0.0) + 1e-9

    volume = (document.get("constraints") or {}).get("volume") or {}
    groups = volume.get("groups") or []
    mrv = (document.get("trims") or {}).get("mrv") or {}
    before = estimate(sets)
    fill = [0] * len(chosen)
    target = float(plan["target_minutes"])
    while estimate(sets) < target:
        progressed = False
        for position, (slot, candidate, _entry) in enumerate(chosen):
            if estimate(sets) >= target:
                break
            if (
                slot.get("role") != "accessory"
                or slot["scheme"].get("power")
                or sets[position] >= cap
            ):
                continue
            trial = list(sets)
            trial[position] += 1
            if estimate(trial) > target:
                continue
            key = candidate.get("volume_target_key")
            blocked = False
            if key is not None:
                for group in groups:
                    if group.get("group") == key:
                        band_high = float(group["target_sets"]) + max(
                            float(volume.get("band_min_sets") or 0.0),
                            float(volume.get("tolerance") or 0.0)
                            * float(group["target_sets"]),
                        )
                        if (
                            float(group["done_sets"]) + group_sets(trial, key)
                            > band_high + 1e-9
                        ):
                            blocked = True
                if mrv.get("enabled"):
                    for fact in mrv.get("groups") or []:
                        if fact.get("group") == key and (
                            float(fact["prior_sets"]) + group_sets(trial, key)
                            > float(fact["mrv"]) + 1e-9
                        ):
                            blocked = True
            if blocked:
                continue
            if groups:
                total_done = sum(float(g["done_sets"]) for g in groups)
                total_session = sum(
                    group_sets(trial, str(g["group"])) for g in groups
                )
                if (
                    total_done + total_session
                    > float(volume.get("band_high_total_sets") or 0.0) + 1e-9
                ):
                    continue
            if not spinal_ok(trial):
                continue
            sets = trial
            fill[position] += 1
            progressed = True
        if not progressed:
            break
    after = estimate(sets)
    outcome = _accessory_outcome(
        plan, "applied" if after >= target else "partial"
    )
    outcome.update(
        {
            "before_minutes": before,
            "after_minutes": after,
            "added_sets": sum(fill),
            "capped_sets": sum(capped),
            "filled": [
                {"slot_id": slot["id"], "added_sets": added}
                for (slot, _c, _e), added in zip(chosen, fill, strict=True)
                if added > 0
            ],
        }
    )
    return sets, fill, capped, outcome


def _covers(candidate: dict[str, Any], required: str) -> bool:
    return candidate.get("volume_target_key") == required or candidate.get("pattern") == required


def _uncovered_required(
    required: list[str], chosen: list[dict[str, Any]]
) -> list[str]:
    """Required patterns not matchable to distinct chosen slots (Kuhn)."""
    adjacency = [
        [i for i, c in enumerate(chosen) if _covers(c, pattern)] for pattern in required
    ]
    matched_slot: dict[int, int] = {}

    def augment(pattern_index: int, seen: set[int]) -> bool:
        for slot_index in adjacency[pattern_index]:
            if slot_index in seen:
                continue
            seen.add(slot_index)
            if slot_index not in matched_slot or augment(matched_slot[slot_index], seen):
                matched_slot[slot_index] = pattern_index
                return True
        return False

    uncovered = []
    for index, pattern in enumerate(required):
        if not augment(index, set()):
            uncovered.append(pattern)
    return uncovered


def _uncovered_required_units(
    required: list[str], units: list[list[dict[str, Any]]]
) -> list[str]:
    """Required patterns not matchable to distinct eligible search units (Kuhn)."""
    adjacency = [
        [
            unit_index
            for unit_index, candidates in enumerate(units)
            if any(_covers(candidate, pattern) for candidate in candidates)
        ]
        for pattern in required
    ]
    matched_unit: dict[int, int] = {}

    def augment(pattern_index: int, seen: set[int]) -> bool:
        for unit_index in adjacency[pattern_index]:
            if unit_index in seen:
                continue
            seen.add(unit_index)
            if unit_index not in matched_unit or augment(
                matched_unit[unit_index], seen
            ):
                matched_unit[unit_index] = pattern_index
                return True
        return False

    uncovered: list[str] = []
    for index, pattern in enumerate(required):
        if not augment(index, set()):
            uncovered.append(pattern)
    return uncovered


def _eligible_units(
    document: dict[str, Any],
    eligibility: dict[str, Any],
    accessory_plan: dict[str, Any] | None,
) -> list[list[dict[str, Any]]]:
    """Eligible candidate pools grouped as search units (slots or choose-one groups)."""
    slots = [slot for slot in document.get("slots") or [] if isinstance(slot, dict)]
    groups = [
        group
        for group in document.get("choose_one_groups") or []
        if isinstance(group, dict)
    ]
    grouped: set[str] = set()
    units: list[list[dict[str, Any]]] = []
    for group in groups:
        group_slots = group.get("slot_ids") or []
        candidates: list[dict[str, Any]] = []
        for slot in slots:
            if slot.get("id") not in group_slots:
                continue
            grouped.add(str(slot.get("id")))
            if accessory_plan is not None and slot.get("essential"):
                continue
            candidates.extend(_eligible(slot, eligibility))
        if candidates:
            units.append(candidates)
    for slot in slots:
        if str(slot.get("id")) in grouped:
            continue
        if accessory_plan is not None and slot.get("essential"):
            continue
        candidates = _eligible(slot, eligibility)
        if candidates:
            units.append(candidates)
    return units


def _structural_violations(output: dict[str, Any]) -> list[Violation]:
    """Shape violations in a malformed output document.

    The semantic checks below dereference nested output structure
    (``assignment[i].top_set.back_offs[j]`` and friends); this pass runs
    first so a malformed document is reported as ``malformed_output``
    violations instead of raising ``AttributeError``/``TypeError`` out
    of the checker. Only structure is judged here, never values.
    """
    violations: list[Violation] = []

    def fail(message: str) -> None:
        violations.append(Violation("malformed_output", message))

    def is_dict_or_none(value: Any) -> bool:
        return value is None or isinstance(value, dict)

    def is_list_of_dicts(value: Any) -> bool:
        return isinstance(value, list) and all(
            isinstance(row, dict) for row in value
        )

    if not is_dict_or_none(output.get("error")):
        fail("error is not a JSON object")
    if not is_dict_or_none(output.get("infeasibility")):
        fail("infeasibility is not a JSON object")
    diagnostics = output.get("diagnostics")
    if not is_dict_or_none(diagnostics):
        fail("diagnostics is not a JSON object")
    elif isinstance(diagnostics, dict):
        if not is_dict_or_none(diagnostics.get("search")):
            fail("diagnostics.search is not a JSON object")
        if not is_dict_or_none(diagnostics.get("quality_key")):
            fail("diagnostics.quality_key is not a JSON object")
        if not is_dict_or_none(diagnostics.get("undulation")):
            fail("diagnostics.undulation is not a JSON object or null")
        elif isinstance(diagnostics.get("undulation"), dict):
            undulation = diagnostics["undulation"]
            if undulation.get("plan") is not None and not is_list_of_dicts(
                undulation.get("plan")
            ):
                fail("diagnostics.undulation.plan is not a list of JSON objects")
            if undulation.get("applied") is not None and not is_list_of_dicts(
                undulation.get("applied")
            ):
                fail(
                    "diagnostics.undulation.applied is not a list of JSON objects"
                )
        if diagnostics.get("under_mev") is not None and not isinstance(
            diagnostics.get("under_mev"), dict
        ):
            fail("diagnostics.under_mev is not a JSON object")
        elif isinstance(diagnostics.get("under_mev"), dict):
            under_mev = diagnostics["under_mev"]
            for field in ("changes", "exercise_ids"):
                value = under_mev.get(field)
                if value is not None and not (
                    isinstance(value, list)
                    and all(isinstance(item, str) for item in value)
                ):
                    fail(f"diagnostics.under_mev.{field} is not a list of strings")
            for field in ("injury_blocked", "blocked"):
                if under_mev.get(field) is not None and not is_list_of_dicts(
                    under_mev.get(field)
                ):
                    fail(
                        f"diagnostics.under_mev.{field} is not a list of JSON objects"
                    )
        for field in ("deload", "deload_suggestion", "deload_evaluation"):
            if not is_dict_or_none(diagnostics.get(field)):
                fail(f"diagnostics.{field} is not a JSON object or null")
        if diagnostics.get("load_adjustment") is not None and not isinstance(
            diagnostics.get("load_adjustment"), dict
        ):
            fail("diagnostics.load_adjustment is not a JSON object")
        for field in (
            "back_flare", "trims", "spinal_week", "technique", "minimum", "time_fit",
            "accessory_shape",
        ):
            if not is_dict_or_none(diagnostics.get(field)):
                fail(f"diagnostics.{field} is not a JSON object or null")
        if diagnostics.get("load_stack") is not None and not isinstance(
            diagnostics.get("load_stack"), dict
        ):
            fail("diagnostics.load_stack is not a JSON object")
        if diagnostics.get("continuity") is not None and not isinstance(
            diagnostics.get("continuity"), dict
        ):
            fail("diagnostics.continuity is not a JSON object")
        if diagnostics.get("accessory_only") is not None and not isinstance(
            diagnostics.get("accessory_only"), dict
        ):
            fail("diagnostics.accessory_only is not a JSON object")
    if output.get("warnings") is not None and not is_list_of_dicts(
        output.get("warnings")
    ):
        fail("warnings is not a list of JSON objects")
    if output.get("volume_ledger") is not None and not is_list_of_dicts(
        output.get("volume_ledger")
    ):
        fail("volume_ledger is not a list of JSON objects")
    omitted_patterns = output.get("omitted_required_patterns")
    if omitted_patterns is not None and not (
        isinstance(omitted_patterns, list)
        and all(isinstance(pattern, str) for pattern in omitted_patterns)
    ):
        fail("omitted_required_patterns is not a list of strings")
    assignment = output.get("assignment")
    if assignment is not None and not isinstance(assignment, list):
        fail("assignment is not a list")
        return violations
    for index, entry in enumerate(assignment or []):
        if not isinstance(entry, dict):
            fail(f"assignment[{index}] is not a JSON object")
            continue
        for field in ("slot_id", "exercise_id"):
            if entry.get(field) is not None and not isinstance(
                entry.get(field), str
            ):
                fail(f"assignment[{index}].{field} is not a string")
        if entry.get("modifier_reasons") is not None and not isinstance(
            entry.get("modifier_reasons"), list
        ):
            fail(f"assignment[{index}].modifier_reasons is not a list")
        if not is_dict_or_none(entry.get("load_reduction")):
            fail(f"assignment[{index}].load_reduction is not a JSON object")
        if entry.get("flare_state") is not None and not isinstance(
            entry.get("flare_state"), str
        ):
            fail(f"assignment[{index}].flare_state is not a string")
        dose_entry = entry.get("dose")
        if dose_entry is not None and (
            not isinstance(dose_entry, dict)
            or dose_entry.get("kind") not in ("bodyweight", "added_kg")
            or (
                dose_entry.get("kind") == "added_kg"
                and _num(dose_entry.get("kg")) is None
            )
        ):
            fail(f"assignment[{index}].dose is not a typed dose ceiling")
        if entry.get("load_stack_capped") is not None and not isinstance(
            entry.get("load_stack_capped"), bool
        ):
            fail(f"assignment[{index}].load_stack_capped is not a boolean")
        if entry.get("dup_scheme_name") is not None and not isinstance(
            entry.get("dup_scheme_name"), str
        ):
            fail(f"assignment[{index}].dup_scheme_name is not a string or null")
        for field in (
            "sets", "reps_low", "reps_high", "under_mev_added_sets",
            "accessory_fill_sets", "accessory_capped_sets",
        ):
            value = entry.get(field)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int)
            ):
                fail(f"assignment[{index}].{field} is not an integer")
        for field in ("load_kg", "adjusted_e1rm_kg"):
            value = entry.get(field)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, (int, float))
            ):
                fail(f"assignment[{index}].{field} is not a number")
        # Schema v11 typed RIR: absolute targets are working RIR
        # 0..=5 or null; the stored warm-up sentinel (6) in a
        # working field is malformed output.
        for field in ("rir_low", "rir_high", "effective_rir"):
            value = entry.get(field)
            if value is not None and not _is_working_rir(value):
                fail(
                    f"assignment[{index}].{field} is not a working RIR "
                    f"(0..={MAX_WORKING_RIR}) or null"
                )
        if entry.get("warmups") is not None and not is_list_of_dicts(
            entry.get("warmups")
        ):
            fail(f"assignment[{index}].warmups is not a list of JSON objects")
        elif isinstance(entry.get("warmups"), list):
            for rung_index, rung in enumerate(entry["warmups"]):
                if rung.get("rir") != "warm_up":
                    fail(
                        f"assignment[{index}].warmups[{rung_index}].rir "
                        "is not 'warm_up'"
                    )
        top_set = entry.get("top_set")
        if not is_dict_or_none(top_set):
            fail(f"assignment[{index}].top_set is not a JSON object")
        elif isinstance(top_set, dict):
            if not is_dict_or_none(top_set.get("top_set")):
                fail(f"assignment[{index}].top_set.top_set is not a JSON object")
            back_offs = top_set.get("back_offs")
            if back_offs is not None and not is_list_of_dicts(back_offs):
                fail(
                    f"assignment[{index}].top_set.back_offs is not a list "
                    "of JSON objects"
                )
            groups = [top_set.get("top_set"), *(back_offs or [])]
            for group in groups:
                if isinstance(group, dict):
                    value = group.get("rir")
                    if value is not None and not _is_working_rir(value):
                        fail(
                            f"assignment[{index}].top_set group rir is not "
                            f"a working RIR (0..={MAX_WORKING_RIR}) or null"
                        )
    return violations


def _input_working_rir_fields(
    document: dict[str, Any],
) -> list[tuple[str, Any]]:
    """Every absolute RIR field in an input document, named.

    Targets, floors, caps and window bounds only — deltas
    (`rir_add`, `rir_bump`, `continuity_rir_bump`) are distances
    and deliberately absent. Nullable fields report `None`,
    which the caller accepts.
    """
    fields: list[tuple[str, Any]] = []

    def add(where: str, block: Any, *keys: str) -> None:
        if isinstance(block, dict):
            for key in keys:
                fields.append((f"{where}.{key}", block.get(key)))

    for slot in document.get("slots") or []:
        if not isinstance(slot, dict):
            continue
        slot_id = slot.get("id")
        add(f"slots[{slot_id}].scheme", slot.get("scheme"), "rir_low", "rir_high")
        add(f"slots[{slot_id}].dup", slot.get("dup"), "top_rir", "fallback_top_rir")
        for candidate in slot.get("candidates") or []:
            if isinstance(candidate, dict):
                add(
                    f"slots[{slot_id}].candidates"
                    f"[{candidate.get('exercise_id')}].rir_window",
                    candidate.get("rir_window"),
                    "min",
                    "max",
                )
    constraints = document.get("constraints") or {}
    add("constraints.top_set", constraints.get("top_set"),
        "fallback_above_rir", "top_rir")
    deload = document.get("deload") or {}
    add("deload.config", deload.get("config"), "primary_rir_cap")
    session_fit = document.get("session_fit") or {}
    add("session_fit.technique", session_fit.get("technique"),
        "rir_floor", "rir_cap")
    settings = document.get("settings") or {}
    add("settings.modifiers", settings.get("modifiers"),
        "flare_rir_floor", "mild_flare_rir_floor")
    add("settings.load_adjustment", settings.get("load_adjustment"), "rir_cap")
    return fields

def validate_output(
    document: dict[str, Any],
    output: dict[str, Any],
    *,
    prepared: dict[str, Any] | None = None,
) -> list[Violation]:
    """Validate a Rust output document against its input document.

    Returns every violation found (empty list = valid). Never raises on a
    malformed output: malformed is itself reported as violations, because
    the harness must classify, not crash, on a bad Rust result.

    `prepared` may carry the already-computed `prepare_document(document)`
    result. Supplying it lets a caller that also uses that prepared document
    for conversion avoid deriving the same facts twice; the guard still
    validates the Rust output independently.
    """
    violations: list[Violation] = []

    def fail(code: str, message: str, slot_id: str | None = None) -> None:
        violations.append(Violation(code, message, slot_id))

    if not isinstance(output, dict):
        return [Violation("malformed_output", "output is not a JSON object")]
    structural = _structural_violations(output)
    if structural:
        return structural
    status = output.get("status")
    if status == "error":
        error = output.get("error") or {}
        return [
            Violation(
                "error_output",
                f"core rejected the input document: {error.get('code')}: "
                f"{error.get('message') or error}",
            )
        ]
    if output.get("schema_version") != document.get("schema_version"):
        fail(
            "schema_version_mismatch",
            f"output schema_version {output.get('schema_version')!r} != "
            f"input {document.get('schema_version')!r}",
        )
    if document.get("schema_version") != SUPPORTED_SCHEMA_VERSION:
        fail(
            "unsupported_input_version",
            f"input schema_version {document.get('schema_version')!r} is not "
            f"{SUPPORTED_SCHEMA_VERSION}; checker rules are written for v"
            f"{SUPPORTED_SCHEMA_VERSION}",
        )
        return violations

    # Schema v18 raw input: independently re-derive the core-owned facts
    # (hinge day, block week, DUP, competition/top-set, exposure,
    # continuity) before the checks below consume them.
    try:
        document = _prepare_document(document) if prepared is None else prepared
    except (KeyError, TypeError, ValueError) as exc:
        return violations + [
            Violation("malformed_input", f"input preparation failed: {exc}")
        ]

    # Schema v11 typed RIR in the input document: every absolute
    # target/floor/cap/window bound is a working RIR 0..=5. The
    # core rejects anything above at decode, so such a document
    # paired with a resolved output is itself a violation; the
    # re-derivations below also assume the range.
    violations_before = len(violations)
    for where, value in _input_working_rir_fields(document):
        if value is not None and not _is_working_rir(value):
            fail(
                "rir_out_of_range",
                f"input {where} is {value!r}, not a working RIR "
                f"(0..={MAX_WORKING_RIR}); a warm-up is not an effort "
                "target (DEC-RIR-01)",
            )
    if len(violations) > violations_before:
        return violations

    # DEC-RESOLVER-14 absorbed-bump limit is supplied policy: a
    # document without it (or with a non-integer/negative value) is
    # malformed, never judged against a compiled default.
    max_absorbed = (
        (document.get("constraints") or {}).get("top_set") or {}
    ).get("max_absorbed_rir_bump")
    if (
        not isinstance(max_absorbed, int)
        or isinstance(max_absorbed, bool)
        or max_absorbed < 0
    ):
        fail(
            "max_absorbed_rir_bump_missing",
            f"input constraints.top_set.max_absorbed_rir_bump is "
            f"{max_absorbed!r}, not a supplied non-negative integer "
            f"(DEC-RESOLVER-14 policy from YAML)",
        )
        return violations

    # Schema v24 explicit accessory-only shape invariants, from
    # typed facts only: a document stating the shape while
    # carrying main/essential work, required patterns, the deeper
    # main tier or a non-positive target is malformed input, and
    # a resolved output for it is a violation.
    minimum_facts = (document.get("session_fit") or {}).get("minimum") or {}
    if minimum_facts.get("accessories_only"):
        problems = []
        if not minimum_facts.get("requested") or minimum_facts.get("include_main"):
            problems.append("accessories_only without a requested minimum "
                            "or with include_main")
        target = minimum_facts.get("target_minutes")
        if not isinstance(target, int) or isinstance(target, bool) or target <= 0:
            problems.append(f"accessories_only target {target!r} is not positive")
        if any(
            isinstance(slot, dict)
            and (slot.get("essential") or slot.get("role") == "main")
            for slot in document.get("slots") or []
        ):
            problems.append("accessories_only document carries essential/main slots")
        if (document.get("constraints") or {}).get("required_patterns"):
            problems.append("accessories_only document carries required patterns")
        if not document.get("slots"):
            problems.append("accessories_only document carries no slots")
        for problem in problems:
            fail("accessory_only_shape_invalid", problem)
        if problems:
            return violations

    for problem in _continuity_fact_violations(document):
        fail("continuity_mismatch", problem)
    # Typed load facts (schema v15): every candidate's fact must
    # validate against its slot, resolved or infeasible — an
    # inconsistent fact is malformed input, never a guessed load.
    for slot in document.get("slots") or []:
        if not isinstance(slot, dict):
            continue
        for candidate in slot.get("candidates") or []:
            if isinstance(candidate, dict):
                problem = load_fact_error(slot, candidate)
                if problem is not None:
                    fail(
                        "load_fact_invalid",
                        f"slot {slot.get('id')} exercise "
                        f"{candidate.get('exercise_id')}: {problem}",
                        slot.get("id") if isinstance(slot.get("id"), str) else None,
                    )
    eligibility_early = (document.get("settings") or {}).get("eligibility") or {}
    accessory_plan = _accessory_plan(document, eligibility_early)
    diagnostics = output.get("diagnostics") or {}
    search = diagnostics.get("search") or {}
    budget = search.get("node_budget")
    nodes = search.get("nodes_visited")
    if isinstance(budget, int) and isinstance(nodes, int) and nodes > budget:
        fail("node_budget_exceeded", f"nodes_visited {nodes} > node_budget {budget}")
    if search.get("budget_bound") and search.get("exhaustive"):
        fail("search_stats_inconsistent", "budget_bound and exhaustive both true")

    if status == "infeasible":
        infeasibility = output.get("infeasibility") or {}
        if infeasibility.get("constraint") not in INFEASIBLE_CONSTRAINTS:
            fail(
                "malformed_infeasible",
                f"unknown infeasibility constraint {infeasibility.get('constraint')!r}",
            )
        if output.get("assignment"):
            fail("malformed_infeasible", "infeasible output carries an assignment")
        # Programme shaping has no assignment to shape on an
        # infeasible result (issue #96): the core emits no undulation
        # outcome and the default (empty) under-MEV outcome. Anything
        # else would let a tampered infeasible document smuggle a
        # DUP/under-MEV claim past the gate.
        if diagnostics.get("undulation") is not None:
            fail(
                "malformed_infeasible",
                "infeasible output carries an undulation outcome",
            )
        under_mev = diagnostics.get("under_mev")
        if under_mev is not None and under_mev != {
            "applied": False,
            "changes": [],
            "exercise_ids": [],
            "injury_blocked": [],
            "blocked": [],
        }:
            fail(
                "malformed_infeasible",
                "infeasible output carries a non-default under-MEV outcome",
            )
        if diagnostics.get("deload") is not None:
            fail(
                "malformed_infeasible",
                "infeasible output carries a deload outcome",
            )
        if diagnostics.get("deload_suggestion") is not None:
            fail(
                "malformed_infeasible",
                "infeasible output carries a deload suggestion outcome",
            )
        # The structured evaluation survives infeasibility: a failed
        # reactive trigger is a diagnostic, never a silent negative.
        derived_evaluation = (
            ((document.get("deload") or {}).get("derived") or {})
            .get("evaluation")
        )
        if diagnostics.get("deload_evaluation") != derived_evaluation:
            fail(
                "malformed_infeasible",
                "infeasible deload_evaluation "
                f"{diagnostics.get('deload_evaluation')!r} != recomputed "
                f"{derived_evaluation!r}",
            )
        load_adjustment = diagnostics.get("load_adjustment")
        if load_adjustment is not None and load_adjustment != {
            "applied": False,
            "injury_ceiling_applied": False,
            "lift_reduced": [],
            "per_lift": {},
        }:
            fail(
                "malformed_infeasible",
                "infeasible output carries a non-default load-adjustment outcome",
            )
        if diagnostics.get("back_flare") is not None:
            fail(
                "malformed_infeasible",
                "infeasible output carries a back-flare outcome",
            )
        if diagnostics.get("trims") is not None:
            fail(
                "malformed_infeasible",
                "infeasible output carries a trim outcome",
            )
        if diagnostics.get("spinal_week") is not None:
            fail(
                "malformed_infeasible",
                "infeasible output carries a final spinal week",
            )
        for field in ("technique", "minimum", "time_fit"):
            if diagnostics.get(field) is not None:
                fail(
                    "malformed_infeasible",
                    f"infeasible output carries a {field} outcome",
                )
        stack_floor = (
            ((document.get("settings") or {}).get("modifiers") or {}).get(
                "automatic_load_stack_floor"
            )
        )
        load_stack = diagnostics.get("load_stack")
        if load_stack is not None and not _deep_close(
            load_stack, {"floor": float(stack_floor or 0.0), "capped": []}
        ):
            fail(
                "malformed_infeasible",
                "infeasible output carries a non-default load-stack outcome",
            )
        expected_continuity, _warning = _continuity_outcome(document, [], [])
        if not _deep_close(diagnostics.get("continuity"), expected_continuity):
            fail(
                "malformed_infeasible",
                "infeasible output continuity outcome disagrees with the "
                "calibration fact (bands echo, no items)",
            )
        expected_accessory = _accessory_outcome(
            accessory_plan,
            "infeasible" if accessory_plan is not None else "not_applied",
        )
        if not _deep_close(diagnostics.get("accessory_only"), expected_accessory):
            fail(
                "accessory_only_mismatch",
                f"infeasible diagnostics.accessory_only "
                f"{diagnostics.get('accessory_only')!r} != recomputed "
                f"{expected_accessory!r}",
            )
        warning_pairs_early = [
            (str(w.get("code") or ""), str(w.get("message") or ""))
            for w in output.get("warnings") or []
            if isinstance(w, dict)
        ]
        if accessory_plan is not None:
            if _accessory_warning(document, accessory_plan) not in warning_pairs_early:
                fail(
                    "accessory_only_mismatch",
                    "accessory-only rescue warning missing on infeasible output",
                )
        elif any(code == "accessory_only_fallback" for code, _m in warning_pairs_early):
            fail(
                "accessory_only_mismatch",
                "accessory-only warning present although no rescue triggered",
            )
        return violations
    if status != "resolved":
        fail("malformed_output", f"unknown output status {status!r}")
        return violations

    slots = document.get("slots") or []
    slot_by_id = {slot["id"]: slot for slot in slots}
    template_order = [slot["id"] for slot in slots]
    eligibility = (document.get("settings") or {}).get("eligibility") or {}
    dwell_target = ((document.get("settings") or {}).get("dwell") or {}).get("target")
    assignment = output.get("assignment") or []

    chosen: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
    seen_slots: list[str] = []
    for entry in assignment:
        slot_id = entry.get("slot_id")
        slot = slot_by_id.get(slot_id)
        if slot is None:
            fail("unknown_slot", f"assignment names unknown slot {slot_id!r}", slot_id)
            continue
        if slot_id in seen_slots:
            fail("duplicate_slot", f"slot {slot_id} assigned twice", slot_id)
            continue
        seen_slots.append(slot_id)
        candidate = next(
            (
                c
                for c in slot.get("candidates") or []
                if c.get("exercise_id") == entry.get("exercise_id")
            ),
            None,
        )
        if candidate is None:
            fail(
                "pool_containment",
                f"{entry.get('exercise_id')!r} is not in slot {slot_id}'s pool",
                slot_id,
            )
            continue
        chosen.append((slot, candidate, entry))

    if seen_slots != [s for s in template_order if s in set(seen_slots)]:
        fail("assignment_order", "assignment is not in template order")

    # Pre-trim reconstruction (schema v8): selection chose the
    # assignment before the trims; the spinal trim's removed_slots
    # name what it took out whole. Selection-time checks below
    # (choose-one, essential/voluntary, under-MEV, reductions,
    # spinal selection total, required coverage, stable order,
    # programme outcomes) judge this list; final-entry, ledger and
    # time checks judge `chosen` (the trimmed session).
    trims_diag = diagnostics.get("trims")
    spinal_diag = (
        trims_diag.get("spinal") if isinstance(trims_diag, Mapping) else None
    )
    def removed_rows(diag: Any) -> list[Any]:
        rows = diag.get("removed_slots") if isinstance(diag, Mapping) else None
        return rows if isinstance(rows, list) else []

    removed_claimed = removed_rows(spinal_diag)
    for field in ("minimum", "time_fit"):
        removed_claimed.extend(removed_rows(diagnostics.get(field)))
    pretrim_chosen: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = list(chosen)
    removed_slot_ids: list[str] = []
    for row in removed_claimed:
        if not isinstance(row, dict):
            fail("trim_mismatch", "removed_slots row is not an object")
            continue
        slot_id = row.get("slot_id")
        slot = slot_by_id.get(slot_id)
        if slot is None or slot_id in seen_slots or slot_id in removed_slot_ids:
            fail(
                "trim_mismatch",
                f"removed_slots names {slot_id!r}, not a distinct "
                "unassigned slot",
                slot_id if isinstance(slot_id, str) else None,
            )
            continue
        candidate = next(
            (
                c
                for c in slot.get("candidates") or []
                if c.get("exercise_id") == row.get("exercise_id")
            ),
            None,
        )
        if candidate is None:
            fail(
                "trim_mismatch",
                f"removed_slots exercise {row.get('exercise_id')!r} "
                f"is not in slot {slot_id}'s pool",
                slot_id,
            )
            continue
        removed_slot_ids.append(str(slot_id))
        pretrim_chosen.append((slot, candidate, {}))
    pretrim_chosen.sort(key=lambda row: template_order.index(row[0]["id"]))
    pretrim_seen = [slot["id"] for slot, _c, _e in pretrim_chosen]

    grouped: dict[str, str] = {}
    for group in document.get("choose_one_groups") or []:
        for slot_id in group.get("slot_ids") or []:
            grouped[slot_id] = group["id"]
    for group in document.get("choose_one_groups") or []:
        emitted = [s for s in group.get("slot_ids") or [] if s in pretrim_seen]
        alternatives = [slot_by_id[s] for s in group.get("slot_ids") or [] if s in slot_by_id]
        any_eligible = any(
            _eligible(slot, eligibility)
            for slot in alternatives
            if accessory_plan is None or not slot.get("essential")
        )
        has_main = any(slot.get("role") == "main" for slot in alternatives)
        if len(emitted) > 1:
            fail(
                "choose_one_exactly_one",
                f"group {group['id']} emitted {len(emitted)} alternatives {emitted}",
            )
        elif not emitted and any_eligible:
            fail(
                "choose_one_exactly_one",
                f"group {group['id']} emitted none although an alternative "
                "has eligible candidates",
            )
        elif not emitted and has_main and accessory_plan is None:
            fail(
                "choose_one_exactly_one",
                f"main group {group['id']} empty in a resolved output; "
                "that is typed infeasibility, not a skip",
            )
    for slot in slots:
        if slot["id"] in pretrim_seen or slot["id"] in grouped:
            continue
        if accessory_plan is not None and slot.get("essential"):
            continue  # omitted by the accessory-only rescue
        if slot.get("role") == "main" or (
            slot.get("essential") and _eligible(slot, eligibility)
        ):
            # Main always; essential non-main only when it had eligible
            # candidates (empty pool = injury-modified omission).
            fail(
                "essential_slot_missing",
                f"essential slot {slot['id']} missing from a resolved output",
                slot["id"],
            )
        elif _eligible(slot, eligibility):
            fail(
                "voluntary_skip",
                f"non-essential slot {slot['id']} skipped although it has "
                "eligible candidates",
                slot["id"],
            )

    if accessory_plan is not None:
        for slot, _candidate, _entry in pretrim_chosen:
            if slot.get("essential"):
                fail(
                    "accessory_only_mismatch",
                    f"essential slot {slot['id']} assigned although the "
                    "accessory-only rescue omits essential slots",
                    slot["id"],
                )
    under_added, under_outcome = _under_mev_plan(document, pretrim_chosen)
    fit_document = document.get("session_fit") or {}
    explicit_accessory = bool(
        (fit_document.get("minimum") or {}).get("accessories_only")
    )
    if accessory_plan is not None:
        accessory_sets, accessory_fill, accessory_capped, accessory_expected = (
            _accessory_fill(document, accessory_plan, pretrim_chosen, under_added)
        )
    elif explicit_accessory:
        # Explicit accessory-only session: the same fill toward the
        # requested target; the rescue outcome stays unapplied.
        explicit_plan = {
            "main_slot_id": None,
            "omitted_essential_slot_ids": [],
            "target_minutes": fit_document["minimum"]["target_minutes"],
        }
        accessory_sets, accessory_fill, accessory_capped, _ = _accessory_fill(
            document, explicit_plan, pretrim_chosen, under_added
        )
        accessory_expected = _accessory_outcome(None, "not_applied")
    else:
        accessory_sets = [0] * len(pretrim_chosen)
        accessory_fill = [0] * len(pretrim_chosen)
        accessory_capped = [0] * len(pretrim_chosen)
        accessory_expected = _accessory_outcome(None, "not_applied")
    # Reduction pre-pass over the pre-trim winner, then trims, so
    # final-entry checks can judge trimmed sets/refs.
    reductions: list[dict[str, Any]] = []
    expected_loads: list[dict[str, Any]] = []
    for position, (slot, candidate, _entry) in enumerate(pretrim_chosen):
        pre_sets = (
            accessory_sets[position]
            if accessory_plan is not None or explicit_accessory
            else int(slot["scheme"]["sets"]) + under_added[position]
        )
        expected = _expected_load(slot, candidate, document, pre_sets=pre_sets)
        expected_loads.append(expected)
        reductions.append(expected["reduction"])
    trim_sets, trim_removed, trim_refs, trim_outcome, trim_warnings = _trims(
        document, pretrim_chosen, reductions, under_outcome
    )
    fit_items, fit_outcomes, fit_warnings = _session_fit(
        document,
        pretrim_chosen,
        reductions,
        expected_loads,
        trim_sets,
        trim_removed,
    )
    for position, (slot, candidate, entry) in enumerate(pretrim_chosen):
        slot_id = slot["id"]
        reason = hard_exclusion_reason(slot, candidate, eligibility)
        if reason is not None:
            fail(
                "ineligible_chosen",
                f"{candidate['exercise_id']} chosen for {slot_id} but hard-"
                f"excluded ({reason})",
                slot_id,
            )
        if dwell_target is not None and int(candidate.get("dwell_count") or 0) >= int(
            dwell_target
        ):
            below_cap = [
                c
                for c in _eligible(slot, eligibility)
                if int(c.get("dwell_count") or 0) < int(dwell_target)
            ]
            if below_cap:
                fail(
                    "dwell_cap",
                    f"{candidate['exercise_id']} chosen for {slot_id} at dwell "
                    f"count {candidate.get('dwell_count')} >= target "
                    f"{dwell_target} while {len(below_cap)} eligible candidate(s) "
                    "are below cap",
                    slot_id,
                )
        scheme = slot["scheme"]
        dup_name, final_low, final_high, _fallback = _final_scheme(slot, candidate)
        expected = expected_loads[position]
        reduction = reductions[position]
        if trim_removed[position]:
            continue
        fit = fit_items[position]
        if not fit["kept"]:
            if entry:
                fail(
                    "session_fit_mismatch",
                    f"{slot_id} assigned although minimum/time fit "
                    "recomputation removes it",
                    slot_id,
                )
            continue
        if not entry:
            fail(
                "session_fit_mismatch",
                f"{slot_id} claimed removed by minimum/time fit but "
                "recomputation keeps it",
                slot_id,
            )
            continue
        expected_scheme = {
            "sets": fit["sets"],
            "reps_low": final_low,
            "reps_high": final_high,
            "rir_low": scheme.get("rir_low"),
            "rir_high": scheme.get("rir_high"),
            "dup_scheme_name": dup_name,
            "under_mev_added_sets": under_added[position],
            "accessory_fill_sets": accessory_fill[position],
            "accessory_capped_sets": accessory_capped[position],
        }
        for field, want in expected_scheme.items():
            if entry.get(field) != want:
                fail(
                    "scheme_mismatch",
                    f"{slot_id} {field} {entry.get(field)!r} != final scheme "
                    f"{want!r} (DUP reps / under-MEV / deload sets, issue #96)",
                    slot_id,
                )
        got_reduction = entry.get("load_reduction") or {}
        want_reduction = dict(reduction["load_reduction"])
        want_reduction["technique_ratio"] = fit["technique_ratio"]
        want_reduction["technique_factor"] = fit["technique_factor"]
        want_reduction["supplied_load_ratio"] = (
            want_reduction["supplied_load_ratio"] * fit["technique_ratio"]
        )
        want_refs = list(want_reduction["rationale_refs"])
        for ref in [*trim_refs[position], *fit["refs"]]:
            if ref not in want_refs:
                want_refs.append(ref)
        want_reduction["rationale_refs"] = want_refs
        for field, want in want_reduction.items():
            got = got_reduction.get(field)
            matches = (
                _close(got, want, tol=1e-9) if isinstance(want, float) else got == want
            )
            if not matches:
                fail(
                    "load_reduction_mismatch",
                    f"{slot_id} load_reduction.{field} {got!r} != recomputed "
                    f"{want!r} (injury ceiling / per-lift / deload, issue #96)",
                    slot_id,
                )

        want_load = (
            _dose_load_kg(fit["dose"])
            if fit["dose"] is not None
            else fit["load_kg"]
            if expected["load_kg"] is not None
            else None
        )
        for field in ("load_kg", "adjusted_e1rm_kg"):
            want = want_load if field == "load_kg" else expected[field]
            got = entry.get(field)
            if want is None:
                if got is not None:
                    fail(
                        "load_inconsistent",
                        f"{slot_id} {field} {got!r} but no basis/rule supports "
                        "a value (unknown is never invented)",
                        slot_id,
                    )
            elif not _close(got, want, tol=1e-6):
                fail(
                    "load_inconsistent",
                    f"{slot_id} {field} {got!r} != recomputed {want:.4f} "
                    "(modifiers, Epley at reps-low, round down)",
                    slot_id,
                )
        if entry.get("load_unknown_reason") != expected["load_unknown_reason"]:
            fail(
                "load_inconsistent",
                f"{slot_id} load_unknown_reason "
                f"{entry.get('load_unknown_reason')!r} != "
                f"{expected['load_unknown_reason']!r}",
                slot_id,
            )
        if bool(entry.get("needs_load_basis")) != expected["needs_load_basis"]:
            fail(
                "load_inconsistent",
                f"{slot_id} needs_load_basis {entry.get('needs_load_basis')!r} "
                f"!= {expected['needs_load_basis']!r}",
                slot_id,
            )
        if entry.get("effective_rir") != fit["effective_rir"]:
            fail(
                "load_inconsistent",
                f"{slot_id} effective_rir {entry.get('effective_rir')!r} != "
                f"{fit['effective_rir']!r}",
                slot_id,
            )
        if entry.get("flare_state") != reduction["flare_state"]:
            fail(
                "back_flare_mismatch",
                f"{slot_id} flare_state {entry.get('flare_state')!r} != "
                f"recomputed {reduction['flare_state']!r}",
                slot_id,
            )
        want_dose = fit["dose"]
        got_dose = entry.get("dose")
        if not _dose_matches(got_dose, want_dose):
            fail(
                "back_flare_mismatch",
                f"{slot_id} dose {got_dose!r} != recomputed {want_dose!r}",
                slot_id,
            )
        if bool(entry.get("load_stack_capped")) != reduction["stack_capped"]:
            fail(
                "load_stack_mismatch",
                f"{slot_id} load_stack_capped "
                f"{entry.get('load_stack_capped')!r} != recomputed "
                f"{reduction['stack_capped']!r}",
                slot_id,
            )
        reasons = entry.get("modifier_reasons") or []
        stack_reason = (
            f"load_stack_cap:floor"
            f"{float(((document.get('settings') or {}).get('modifiers') or {})['automatic_load_stack_floor']):.3f}"
        )
        if reduction["stack_capped"] and reduction["core_solved"]:
            if stack_reason not in reasons:
                fail(
                    "load_stack_mismatch",
                    f"{slot_id} modifier_reasons {reasons} lacks {stack_reason}",
                    slot_id,
                )
        elif stack_reason in reasons:
            fail(
                "load_stack_mismatch",
                f"{slot_id} modifier_reasons {reasons} carries {stack_reason} "
                "although the cap did not bind core-solved",
                slot_id,
            )
        if candidate.get("e1rm_basis") is None and reasons:
            fail(
                "load_inconsistent",
                f"{slot_id} modifier_reasons {reasons} without an e1RM basis",
                slot_id,
            )
        basis = candidate.get("e1rm_basis")
        if (
            basis is not None
            and expected["flare_adjusted_e1rm_kg"] is not None
            and abs(expected["flare_adjusted_e1rm_kg"] - float(basis["kg"])) > EPS
            and not reasons
        ):
            fail(
                "load_inconsistent",
                f"{slot_id} adjusted e1RM moved from the basis with no "
                "modifier reason recorded",
                slot_id,
            )

        expected_top = fit["top_set"]
        got_top = entry.get("top_set")
        if expected_top is None:
            if got_top is not None:
                fail(
                    "top_set_structure",
                    f"non-main slot {slot_id} carries a top-set block",
                    slot_id,
                )
        elif got_top is None:
            fail(
                "top_set_structure",
                f"main slot {slot_id} has no top-set block",
                slot_id,
            )
        else:
            if got_top.get("status") != expected_top["status"] or got_top.get(
                "reason"
            ) != expected_top["reason"]:
                fail(
                    "top_set_structure",
                    f"{slot_id} top-set {got_top.get('status')}/"
                    f"{got_top.get('reason')} != recomputed "
                    f"{expected_top['status']}/{expected_top['reason']}",
                    slot_id,
                )
            for field in ("top_set", "back_offs"):
                want_groups = expected_top[field]
                got_groups = got_top.get(field)
                want_list = [want_groups] if isinstance(want_groups, dict) else want_groups
                got_list = [got_groups] if isinstance(got_groups, dict) else got_groups
                if want_groups is None:
                    if got_groups is not None:
                        fail(
                            "top_set_structure",
                            f"{slot_id} {field} present but recomputed none",
                            slot_id,
                        )
                    continue
                if not isinstance(got_list, list) or len(got_list) != len(want_list):
                    fail(
                        "top_set_structure",
                        f"{slot_id} {field} group count "
                        f"{len(got_list) if isinstance(got_list, list) else got_list!r} "
                        f"!= {len(want_list)}",
                        slot_id,
                    )
                    continue
                for want, got in zip(want_list, got_list, strict=True):
                    for key in ("sets", "reps_low", "reps_high", "rir"):
                        if got.get(key) != want.get(key):
                            fail(
                                "top_set_structure",
                                f"{slot_id} {field} {key} {got.get(key)!r} != "
                                f"{want.get(key)!r}",
                                slot_id,
                            )
                    if not _close(got.get("load_kg"), float(want["load_kg"])):
                        fail(
                            "top_set_structure",
                            f"{slot_id} {field} load {got.get('load_kg')!r} != "
                            f"recomputed {want['load_kg']:.4f}",
                            slot_id,
                        )

        expected_warmups = fit["warmups"]
        got_warmups = entry.get("warmups") or []
        if len(got_warmups) != len(expected_warmups) or any(
            got.get("reps") != want["reps"]
            or got.get("rir") != "warm_up"
            or not _close(got.get("load_kg"), want["load_kg"])
            for got, want in zip(got_warmups, expected_warmups, strict=False)
        ):
            fail(
                "warmup_ramp",
                f"{slot_id} warmups {got_warmups} != recomputed ramp "
                f"{expected_warmups} (percents of heaviest load, rounded "
                "down, ascending, bar rung)",
                slot_id,
            )

    constraints = document.get("constraints") or {}
    spinal = constraints.get("spinal") or {}
    # Scaled selection total (issue #105): aggregate sets per
    # distinct exercise, highest planned intensity, base x
    # set band x intensity band. Planned intensity: supplied
    # exposure intensity, else Epley ratio at final reps/RIR.
    by_exercise: dict[str, list[Any]] = {}
    spinal_known = True
    for slot, candidate, _entry in pretrim_chosen:
        exercise_id = candidate["exercise_id"]
        cost = candidate.get("spinal_cost")
        if cost is None:
            spinal_known = False
            fail(
                "spinal_unknown_cost",
                f"{exercise_id} chosen for {slot['id']} with unknown spinal "
                "cost; cap feasibility cannot be proved (unknown is not zero)",
                slot["id"],
            )
            continue
        intensity = (candidate.get("exposure") or {}).get("intensity")
        if intensity is None and slot["scheme"].get("rir_low") is not None:
            reps_low = _final_scheme(slot, candidate)[1]
            intensity = 1.0 / (1.0 + (reps_low + slot["scheme"]["rir_low"]) / 30.0)
        entry = by_exercise.setdefault(exercise_id, [float(cost), 0, None])
        entry[1] += int(slot["scheme"]["sets"])
        if intensity is not None:
            entry[2] = intensity if entry[2] is None else max(entry[2], intensity)
    session_spinal = sum(
        base
        * _band_factor(float(sets), spinal.get("set_factors") or [])
        * _band_factor(intensity, spinal.get("intensity_factors") or [])
        for base, sets, intensity in by_exercise.values()
    )
    if spinal_known:
        total = float(spinal.get("spent") or 0.0) + session_spinal
        cap = float(spinal.get("cap") or 0.0)
        if total > cap + EPS:
            fail(
                "spinal_cap",
                f"scaled spinal total {total:.3f} (spent "
                f"{spinal.get('spent')} + session {session_spinal:.3f}) "
                f"exceeds cap {cap:.3f}",
            )
        quality = diagnostics.get("quality_key") or {}
        if quality.get("spinal_total") is not None and not _close(
            quality["spinal_total"], total, tol=1e-6
        ):
            fail(
                "diagnostics_inconsistent",
                f"quality_key.spinal_total {quality['spinal_total']} != "
                f"recomputed {total:.4f}",
            )

    required = constraints.get("required_patterns") or []
    uncovered = _uncovered_required(required, [c for _s, c, _e in pretrim_chosen])
    # Relaxation is structural (omitted_required_patterns), never
    # parsed from the warning message. Coverage is `_covers`
    # (volume-target key or raw pattern), the same semantics as
    # search/relaxation. A relaxed occurrence is excused only when the
    # surviving eligible units cannot match every kept requirement to a
    # distinct unit (an injury can empty a slot, or one choose-one group
    # can be the only cover for two requirements); a mapped pattern
    # still coverable by the eligible units is an over-relaxation.
    relaxed = list(output.get("omitted_required_patterns") or [])
    for pattern in sorted(set(relaxed)):
        if pattern not in required:
            fail(
                "required_pattern_uncovered",
                f"omitted_required_patterns names {pattern!r}, which is "
                "not a required pattern",
            )
            continue
        if relaxed.count(pattern) > required.count(pattern):
            fail(
                "required_pattern_uncovered",
                f"omitted_required_patterns names {pattern!r} "
                f"{relaxed.count(pattern)}x but it is required "
                f"{required.count(pattern)}x",
            )
    kept_required = list(required)
    for pattern in relaxed:
        if pattern in kept_required:
            kept_required.remove(pattern)
    units = _eligible_units(document, eligibility, accessory_plan)
    missing_units = _uncovered_required_units(kept_required, units)
    if missing_units:
        fail(
            "required_pattern_uncovered",
            "required patterns not coverable by distinct eligible slots: "
            f"{missing_units}",
        )
    for pattern in sorted(set(relaxed)):
        if pattern in required and not _uncovered_required_units(
            [*kept_required, pattern], units
        ):
            fail(
                "required_pattern_uncovered",
                f"required pattern {pattern!r} relaxed "
                f"{relaxed.count(pattern)}x although the eligible slots "
                "can still cover it",
            )
    if uncovered and relaxed:
        uncovered = [pattern for pattern in uncovered if pattern not in relaxed]
    if uncovered:
        fail(
            "required_pattern_uncovered",
            f"required patterns not covered by distinct slots: {uncovered}",
        )

    volume = constraints.get("volume") or {}
    ledger = output.get("volume_ledger") or []
    groups = volume.get("groups") or []
    if [row.get("group") for row in ledger] != [g.get("group") for g in groups]:
        fail("volume_ledger", "ledger groups do not match the input volume groups")
    else:
        for group, row in zip(groups, ledger, strict=True):
            session_sets = sum(
                float(entry.get("sets") or 0)
                for _slot, candidate, entry in chosen
                if candidate.get("volume_target_key") == group["group"]
            )
            after = float(group["done_sets"]) + session_sets
            half_width = max(
                float(volume.get("band_min_sets") or 0.0),
                float(volume.get("tolerance") or 0.0) * float(group["target_sets"]),
            )
            band_low = float(group["target_sets"]) - half_width
            band_high = float(group["target_sets"]) + half_width
            position = (
                "under" if after < band_low - EPS else "over" if after > band_high + EPS else "within"
            )
            expected_row = {
                "target_sets": float(group["target_sets"]),
                "done_before_sets": float(group["done_sets"]),
                "session_sets": session_sets,
                "after_sets": after,
                "band_low_sets": band_low,
                "band_high_sets": band_high,
                "deficit_sets": max(0.0, float(group["target_sets"]) - after),
                "surplus_sets": max(0.0, after - float(group["target_sets"])),
            }
            for field, want in expected_row.items():
                if not _close(row.get(field), want, tol=1e-6):
                    fail(
                        "volume_ledger",
                        f"group {group['group']} {field} {row.get(field)!r} "
                        f"!= recomputed {want:.4f}",
                    )
            if row.get("position") != position:
                fail(
                    "volume_ledger",
                    f"group {group['group']} position {row.get('position')!r} "
                    f"!= {position!r}",
                )

    time_settings = (document.get("settings") or {}).get("time") or {}
    expected_minutes = (
        sum(
            float(entry.get("sets") or 0)
            * (
                float(time_settings.get("set_seconds") or 0.0)
                + float(slot["scheme"].get("rest_seconds") or 0)
            )
            + len(entry.get("warmups") or [])
            * float(time_settings.get("warmup_set_seconds") or 0.0)
            for slot, _c, entry in chosen
        )
        / 60.0
    )
    if not _close(output.get("time_estimate_minutes"), expected_minutes, tol=1e-6):
        fail(
            "time_estimate",
            f"time_estimate_minutes {output.get('time_estimate_minutes')!r} "
            f"!= recomputed {expected_minutes:.4f}",
        )

    quality = diagnostics.get("quality_key") or {}
    # Canonical stable order (issue #113 stage 3): sorted pairs, so the
    # seeded tie key is recomputable from seed_used and this signature.
    stable = sorted(
        f"{slot['id']}={candidate.get('exercise_id')}"
        for slot, candidate, _e in pretrim_chosen
    )
    if quality.get("stable_order") is not None and quality["stable_order"] != stable:
        fail(
            "diagnostics_inconsistent",
            "quality_key.stable_order does not match the assignment",
        )
    # Programme diagnostics (issue #96): DUP outcome and under-MEV
    # outcome must match recomputation, and their warnings must be
    # present with the Python-parity messages.
    facts = document.get("undulation")
    got_undulation = diagnostics.get("undulation")
    warning_messages = [str(w.get("message") or "") for w in output.get("warnings") or []]
    if not facts:
        if got_undulation is not None:
            fail("undulation_mismatch", "undulation outcome present without a plan")
    else:
        expected_applied = []
        for slot, candidate, _entry in pretrim_chosen:
            name, low, high, fallback_used = _final_scheme(slot, candidate)
            if name is None:
                continue
            expected_applied.append(
                {
                    "slot_id": slot["id"],
                    "exercise_id": candidate.get("exercise_id"),
                    "layer": (slot.get("dup") or {}).get("layer"),
                    "scheme_name": name,
                    "reps_low": low,
                    "reps_high": high,
                    "fallback_used": fallback_used,
                }
            )
            dup = slot.get("dup") or {}
            if not fallback_used and candidate.get("exercise_id") in (
                dup.get("warning_exercise_ids") or ()
            ):
                want = (
                    "DEC-RESOLVER-04: maximal hinge allowed for "
                    f"{candidate.get('exercise_id')}; the ordinal spinal cap is "
                    "load-blind, so treat the exposure with care"
                )
                if want not in warning_messages:
                    fail("undulation_mismatch", f"maximal-hinge warning missing: {want}")
        expected_undulation = {
            "cycle_week": facts.get("cycle_week"),
            "plan": facts.get("plan"),
            "applied": expected_applied,
        }
        if got_undulation != expected_undulation:
            fail(
                "undulation_mismatch",
                f"diagnostics.undulation {got_undulation!r} != recomputed "
                f"{expected_undulation!r}",
            )
        detail = ", ".join(
            f"{row.get('layer')} {row.get('scheme_name')}"
            for row in facts.get("plan") or []
        )
        if f"DUP week {facts.get('cycle_week')}: {detail}" not in warning_messages:
            fail("undulation_mismatch", "DUP week warning missing or misstated")
    if diagnostics.get("under_mev") != under_outcome:
        fail(
            "under_mev_mismatch",
            f"diagnostics.under_mev {diagnostics.get('under_mev')!r} != "
            f"recomputed {under_outcome!r}",
        )
    if under_outcome["changes"]:
        want = (
            "MOD-VOL-002: under-MEV accessory progression: "
            + ", ".join(under_outcome["changes"])
        )
        if want not in warning_messages:
            fail("under_mev_mismatch", f"under-MEV warning missing: {want}")
    if under_outcome["injury_blocked"]:
        want = "MOD-INJURY-001: no added volume on " + ", ".join(
            f"{row['key']} ({str(row['region']).replace('_', ' ')})"
            for row in under_outcome["injury_blocked"]
        )
        if want not in warning_messages:
            fail("under_mev_mismatch", f"under-MEV injury warning missing: {want}")
    # Load-reduction diagnostics (schema v7): outcomes and warnings
    # must match recomputation exactly (note parity).
    expected_load_adjustment = {
        "applied": any(row["reduced"] for row in reductions),
        "injury_ceiling_applied": any(
            row["load_reduction"]["injury_ceiling"] < 1.0 for row in reductions
        ),
        "lift_reduced": [
            candidate.get("exercise_id")
            for (_slot, candidate, _entry), row in zip(pretrim_chosen, reductions, strict=True)
            if row["lift_stepped"]
        ],
        "per_lift": {
            candidate.get("exercise_id"): row["per_lift"]
            for (_slot, candidate, _entry), row in zip(pretrim_chosen, reductions, strict=True)
        },
    }
    if diagnostics.get("load_adjustment") != expected_load_adjustment:
        fail(
            "load_adjustment_mismatch",
            f"diagnostics.load_adjustment {diagnostics.get('load_adjustment')!r} "
            f"!= recomputed {expected_load_adjustment!r}",
        )
    warning_pairs = [
        (str(w.get("code") or ""), str(w.get("message") or ""))
        for w in output.get("warnings") or []
    ]
    if expected_load_adjustment["applied"]:
        pieces = []
        if expected_load_adjustment["injury_ceiling_applied"]:
            pieces.append("injury ceiling applied")
        if expected_load_adjustment["lift_reduced"]:
            pieces.append(
                "per-lift adjustment applied: "
                + ", ".join(expected_load_adjustment["lift_reduced"])
            )
        want_pair = (
            "load_adjustment",
            "automatic load adjustment: " + "; ".join(pieces),
        )
        if want_pair not in warning_pairs:
            fail("load_adjustment_mismatch", f"load-adjustment warning missing: {want_pair}")
    elif any(code == "load_adjustment" for code, _msg in warning_pairs):
        fail(
            "load_adjustment_mismatch",
            "load-adjustment warning present although nothing was reduced",
        )
    deload_doc = document.get("deload") or {}
    derived_deload = deload_doc.get("derived") or {}
    decision = derived_deload.get("applied")
    if decision:
        cfg = deload_doc.get("config") or {}
        expected_deload = {
            **decision,
            "set_reduction": cfg.get("set_reduction"),
            "minimum_sets": cfg.get("minimum_sets"),
            "load_multiplier": cfg.get("load_multiplier"),
            "rir_add": cfg.get("rir_add"),
            "items_changed_sets": sum(
                1 for row in reductions if row["deload_changed_sets"]
            ),
            "items_changed_loads": sum(
                1 for row in reductions if row["deload_changed_load"]
            ),
            "rir_capped": sum(1 for row in reductions if row["deload_rir_capped"]),
        }
        if diagnostics.get("deload") != expected_deload:
            fail(
                "deload_mismatch",
                f"diagnostics.deload {diagnostics.get('deload')!r} != "
                f"recomputed {expected_deload!r}",
            )
    elif diagnostics.get("deload") is not None:
        fail("deload_mismatch", "deload outcome present without a decision")
    suggestion = derived_deload.get("suggestion")
    if diagnostics.get("deload_suggestion") != suggestion:
        fail(
            "deload_mismatch",
            f"diagnostics.deload_suggestion "
            f"{diagnostics.get('deload_suggestion')!r} != recomputed "
            f"{suggestion!r}",
        )
    if diagnostics.get("deload_evaluation") != derived_deload.get("evaluation"):
        fail(
            "deload_mismatch",
            f"diagnostics.deload_evaluation "
            f"{diagnostics.get('deload_evaluation')!r} != recomputed "
            f"{derived_deload.get('evaluation')!r}",
        )
    # The core returns structured facts only; deload copy is
    # adapter-composed, so a core deload warning is a violation.
    if any(
        code in ("deload_applied", "deload_suggestion")
        for code, _msg in warning_pairs
    ):
        fail("deload_mismatch", "core output carries deload copy")

    # Back-flare / load-stack / trim diagnostics (schema v8):
    # outcomes and warnings must match recomputation exactly.
    flare_facts = document.get("back_flare")
    if flare_facts:
        expected_back_flare: dict[str, Any] | None = {
            "held": [
                candidate.get("exercise_id")
                for (_slot, candidate, _entry), row in zip(
                    pretrim_chosen, reductions, strict=True
                )
                if row["hold_raised"]
            ],
            "reviewed_unchanged": [
                candidate.get("exercise_id")
                for (_slot, candidate, _entry), row in zip(
                    pretrim_chosen, reductions, strict=True
                )
                if row["flare_state"] == "reviewed"
            ],
            "dose": [
                candidate.get("exercise_id")
                for (_slot, candidate, _entry), row in zip(
                    pretrim_chosen, reductions, strict=True
                )
                if row["flare_state"] == "dose" and row["dose"] is not None
            ],
        }
        parts = []
        if expected_back_flare["held"]:
            parts.append("held " + ", ".join(expected_back_flare["held"]))
        if expected_back_flare["dose"]:
            parts.append("erector dose " + ", ".join(expected_back_flare["dose"]))
        if expected_back_flare["reviewed_unchanged"]:
            parts.append(
                "reviewed unchanged "
                + ", ".join(expected_back_flare["reviewed_unchanged"])
            )
        level = int(flare_facts.get("level") or 0)
        want_back_flare: tuple[str, str] | None = (
            "back_flare",
            f"MOD-BACK-001: {'mild ' if flare_facts.get('severity') == 'mild' else ''}back flare "
            f"(level {level}, {flare_facts.get('on') or ''}); "
            + ("; ".join(parts) if parts else "no item needed a change"),
        )
    else:
        expected_back_flare = None
        want_back_flare = None
    if diagnostics.get("back_flare") != expected_back_flare:
        fail(
            "back_flare_mismatch",
            f"diagnostics.back_flare {diagnostics.get('back_flare')!r} != "
            f"recomputed {expected_back_flare!r}",
        )
    expected_continuity, want_continuity = _continuity_outcome(
        document, pretrim_chosen, reductions
    )
    if not _deep_close(diagnostics.get("continuity"), expected_continuity):
        fail(
            "continuity_mismatch",
            f"diagnostics.continuity {diagnostics.get('continuity')!r} != "
            f"recomputed {expected_continuity!r}",
        )
    if want_continuity is not None and want_continuity not in warning_pairs:
        fail(
            "continuity_mismatch",
            f"continuity warning missing: {want_continuity}",
        )
    if want_continuity is None and any(
        code == "continuity" for code, _msg in warning_pairs
    ):
        fail(
            "continuity_mismatch",
            "continuity warning present although no item was amended",
        )
    stack_floor = float(
        ((document.get("settings") or {}).get("modifiers") or {})[
            "automatic_load_stack_floor"
        ]
    )
    expected_stack = {
        "floor": stack_floor,
        "capped": [
            candidate.get("exercise_id")
            for (_slot, candidate, _entry), row in zip(
                pretrim_chosen, reductions, strict=True
            )
            if row["stack_capped"]
        ],
    }
    if not _deep_close(diagnostics.get("load_stack"), expected_stack):
        fail(
            "load_stack_mismatch",
            f"diagnostics.load_stack {diagnostics.get('load_stack')!r} != "
            f"recomputed {expected_stack!r}",
        )
    if not _deep_close(diagnostics.get("trims"), trim_outcome):
        fail(
            "trim_mismatch",
            f"diagnostics.trims {diagnostics.get('trims')!r} != "
            f"recomputed {trim_outcome!r}",
        )
    expected_spinal_week = _spinal_week(
        document,
        [item for item in fit_items.values() if item["kept"]],
    )
    if not _deep_close(diagnostics.get("spinal_week"), expected_spinal_week):
        fail(
            "spinal_week_mismatch",
            f"diagnostics.spinal_week {diagnostics.get('spinal_week')!r} != "
            f"recomputed {expected_spinal_week!r}",
        )
    want_pairs: list[tuple[str, str]] = []
    if want_back_flare is not None:
        want_pairs.append(want_back_flare)
    if expected_stack["capped"]:
        want_pairs.append((
            "load_stack_cap",
            f"automatic load stack capped at "
            f"{(1.0 - stack_floor) * 100:.0f}% reduction: "
            + ", ".join(expected_stack["capped"]),
        ))
    want_pairs.extend(trim_warnings)
    for pair in want_pairs:
        if pair not in warning_pairs:
            fail(
                "trim_mismatch" if pair[0].endswith("trim") or "volume" in pair[0]
                else "back_flare_mismatch" if pair[0] == "back_flare"
                else "load_stack_mismatch",
                f"warning missing: {pair}",
            )
    for code in (
        "back_flare", "load_stack_cap", "exposure_trim",
        "volume_cap_over_mrv", "volume_cap", "spinal_trim",
    ):
        got_count = sum(1 for got_code, _msg in warning_pairs if got_code == code)
        want_count = sum(1 for want_code, _msg in want_pairs if want_code == code)
        if got_count != want_count:
            fail(
                "trim_mismatch",
                f"{code} warning count {got_count} != recomputed {want_count}",
            )
    # Session-fit diagnostics (schema v9): outcomes and warnings
    # must match recomputation exactly, and the supplied facts
    # must be internally consistent (pattern note vs scope,
    # minimum target membership, one time target stated twice).
    fit_facts = document.get("session_fit") or {}
    technique_facts = fit_facts.get("technique") or {}
    patterns = technique_facts.get("patterns")
    pattern_note = technique_facts.get("pattern_note")
    if patterns is None:
        note_consistent = pattern_note is None and bool(
            technique_facts.get("include_main")
        )
    elif isinstance(pattern_note, str):
        note_consistent = patterns == [pattern_note] and not technique_facts.get(
            "include_main"
        )
    elif isinstance(pattern_note, list):
        note_consistent = pattern_note == (
            ["", *patterns] if technique_facts.get("include_main") else patterns
        )
    else:
        note_consistent = False
    if not note_consistent:
        fail(
            "session_fit_mismatch",
            "session_fit.technique pattern_note/include_main inconsistent "
            "with patterns",
        )
    minimum_facts = fit_facts.get("minimum") or {}
    if (
        minimum_facts.get("requested")
        and not minimum_facts.get("accessories_only")
        and minimum_facts.get("target_minutes")
        not in ((fit_facts.get("config") or {}).get("targets_minutes") or [])
    ):
        fail(
            "session_fit_mismatch",
            "session_fit.minimum target is not a configured target",
        )
    time_facts = fit_facts.get("time_fit") or {}
    if time_facts.get("enabled") and time_facts.get("target_minutes") != (
        document.get("constraints") or {}
    ).get("time_target_minutes"):
        fail(
            "session_fit_mismatch",
            "session_fit.time_fit target disagrees with "
            "constraints.time_target_minutes",
        )
    for field in ("technique", "minimum", "time_fit"):
        if not _deep_close(diagnostics.get(field), fit_outcomes[field]):
            fail(
                "session_fit_mismatch",
                f"diagnostics.{field} {diagnostics.get(field)!r} != "
                f"recomputed {fit_outcomes[field]!r}",
            )
    for pair in fit_warnings:
        if pair not in warning_pairs:
            fail("session_fit_mismatch", f"warning missing: {pair}")
    for code in (
        "technique_throttle", "minimum_session", "time_fit", "top_set_resize",
    ):
        got_count = sum(1 for got_code, _msg in warning_pairs if got_code == code)
        want_count = sum(1 for want_code, _msg in fit_warnings if want_code == code)
        if got_count != want_count:
            fail(
                "session_fit_mismatch",
                f"{code} warning count {got_count} != recomputed {want_count}",
            )
    shape_expected = _accessory_shape_outcome(
        document, pretrim_chosen, accessory_sets, accessory_fill
    )
    if not _deep_close(diagnostics.get("accessory_shape"), shape_expected):
        fail(
            "accessory_shape_mismatch",
            f"diagnostics.accessory_shape {diagnostics.get('accessory_shape')!r} "
            f"!= recomputed {shape_expected!r}",
        )
    if not _deep_close(diagnostics.get("accessory_only"), accessory_expected):
        fail(
            "accessory_only_mismatch",
            f"diagnostics.accessory_only {diagnostics.get('accessory_only')!r} "
            f"!= recomputed {accessory_expected!r}",
        )
    if accessory_plan is not None:
        if _accessory_warning(document, accessory_plan) not in warning_pairs:
            fail(
                "accessory_only_mismatch",
                "accessory-only rescue warning missing or misstated",
            )
    elif any(code == "accessory_only_fallback" for code, _msg in warning_pairs):
        fail(
            "accessory_only_mismatch",
            "accessory-only warning present although no rescue triggered",
        )
    warning_codes = [w.get("code") for w in output.get("warnings") or []]
    if bool(search.get("budget_bound")) != ("search_budget_bound" in warning_codes):
        fail(
            "diagnostics_inconsistent",
            "search_budget_bound warning presence does not match "
            "diagnostics.search.budget_bound",
        )
    return violations

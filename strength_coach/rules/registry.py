"""The predicates the constitution names, implemented once each.

A predicate answers one question about a *context* (stored sets, sessions, taxonomy) and
returns an `Evaluation` with evidence. It never mutates and never decides policy: severity
and the veto/downgrade effect belong to `policy`.

The `unknown` verdict is the point of this module. A rule whose inputs do not exist returns
`unknown` with the exact missing input named, never `pass` -- an unassessable rule must not
be silently counted as compliance (AGENTS.md invariant 12).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

import pandas as pd

from strength_coach.utils import exercises as exercises_mod

if TYPE_CHECKING:  # avoids a runtime import cycle: loader validates against this module
    from strength_coach.rules.context import RuleContext
    from strength_coach.rules.loader import Rule, RuleDocument

PASS = "pass"
FAIL = "fail"
UNKNOWN = "unknown"

#: The `check.fn` name of the weekly spinal-cap predicate, defined
#: once so callers that must not run it (the flag-on prescription
#: build, where the core owns the spinal week) name it by reference
#: rather than by a copied string.
WEEKLY_SPINAL_CAP = "weekly_spinal_cap"


@dataclass(frozen=True)
class Evidence:
    """A citable fact. `ref` must resolve (docs/technical/reference/RULES-FORMAT.md §3)."""

    ref: str
    detail: str
    value: float | None = None


@dataclass(frozen=True)
class Evaluation:
    """Resolved rule evaluation with its verdict and supporting evidence."""

    verdict: str
    code: str | None = None
    evidence: tuple[Evidence, ...] = ()
    missing_inputs: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return self.verdict == FAIL

    @property
    def unknown(self) -> bool:
        return self.verdict == UNKNOWN


Predicate = Callable[["RuleDocument", "Rule", "RuleContext"], Evaluation]

_REGISTRY: dict[str, Predicate] = {}


def predicate(name: str) -> Callable[[Predicate], Predicate]:
    """Register a predicate under the name a rule document's `check.fn` uses."""

    def register(fn: Predicate) -> Predicate:
        if name in _REGISTRY:
            raise RuntimeError(f"duplicate predicate registration: {name}")
        _REGISTRY[name] = fn
        return fn

    return register


def get(name: str) -> Predicate:
    try:
        return _REGISTRY[name]
    except KeyError as exc:
        raise KeyError(f"unknown check.fn {name!r}; known: {sorted(_REGISTRY)}") from exc


def registered() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))


# --- helpers ---------------------------------------------------------------


def _set_ref(session_id: str, set_id: int) -> str:
    return f"set:{session_id}/{set_id}"


def iso_week(value: Any) -> str:
    stamp = pd.Timestamp(value).date().isocalendar()
    return f"{stamp.year}-W{stamp.week:02d}"


def _window(params: Mapping[str, Any], exercise_id: str) -> tuple[int, int]:
    default = params.get("default_rir") or {"min": 2, "max": 3}
    override = (params.get("per_exercise_rir") or {}).get(exercise_id) or default
    return int(override["min"]), int(override["max"])


def _unknown(missing: Iterable[str], reason: str, **details: Any) -> Evaluation:
    return Evaluation(
        UNKNOWN,
        code=None,
        missing_inputs=tuple(missing),
        details={"reason": reason, **details},
    )


# --- PRG-RIR-001 -----------------------------------------------------------


@predicate("primary_compound_rir_window")
def primary_compound_rir_window(
    document: RuleDocument, rule: Rule, context: RuleContext
) -> Evaluation:
    """Effort window on primary compounds: no RIR below the floor, no max singles.

    The floor is the veto (the constitution says "no RIR 0-1 sets"); a set *above* the
    window is easier than prescribed, not dangerous, so it is counted and reported but does
    not fail the rule. That reading is recorded as OPEN-QUESTIONS Q7 rather than left
    implicit.
    """
    exercises = document.scope_exercises(rule.scope, context.entities)
    sets = context.sets
    if sets.empty:
        return _unknown(["set.rir"], "no clean sets in the window")

    scoped = sets[sets["exercise_id"].isin(exercises)] if exercises is not None else sets
    rated = scoped[scoped["is_working_set"] & scoped["rir"].notna()]
    if rated.empty:
        return _unknown(
            ["set.rir"],
            "no RIR-rated working sets on primary compounds",
            scope_size=len(exercises or ()),
        )

    params = rule.params
    suspect = {int(v) for v in (params.get("suspect_rir_values") or ())}
    forbid_single = bool(params.get("forbid_max_single", False))
    single_pct = float(params.get("max_single_pct_e1rm", 0.90))

    evidence: list[Evidence] = []
    below = above = 0
    # One window lookup per lift, then a vectorised comparison. Evaluating `_window` per set
    # and looping in Python cost ~0.5 s on a four-week forecast, where the frame is unchanged
    # between entries.
    windows = {
        str(exercise_id): _window(params, str(exercise_id))
        for exercise_id in rated["exercise_id"].unique()
    }
    values = rated["rir"].astype(int)
    lows = rated["exercise_id"].astype(str).map(lambda e: windows[str(e)][0])
    highs = rated["exercise_id"].astype(str).map(lambda e: windows[str(e)][1])
    below_mask = values < lows
    if suspect:
        below_mask = below_mask | values.isin(suspect)
    above_mask = ~below_mask & (values > highs)
    below = int(below_mask.sum())
    above = int(above_mask.sum())
    for row in rated[below_mask].itertuples(index=False):
        low, high = windows[str(row.exercise_id)]
        evidence.append(
            Evidence(
                ref=_set_ref(str(row.session_id), int(cast(Any, row.set_id))),
                detail=f"{row.exercise_id} at RIR {int(cast(Any, row.rir))}, window {low}-{high}",
                value=float(cast(Any, row.rir)),
            )
        )

    singles = 0
    reference = _e1rm_reference(scoped)
    if forbid_single and reference:
        # A single is compared against the lift's best e1RM from *multi-rep* sets. Judging
        # it against its own e1RM would flag every single, since a single trivially equals
        # ~97% of the e1RM extrapolated from itself.
        for row in scoped.itertuples(index=False):
            reps = getattr(row, "reps", None)
            if reps is None or pd.isna(reps) or int(reps) != 1:
                continue
            reference_e1rm = reference.get(str(row.exercise_id))
            load = getattr(row, "e1rm_load_kg", None)
            if reference_e1rm is None or load is None or pd.isna(load):
                continue
            if float(load) >= single_pct * reference_e1rm:
                singles += 1
                evidence.append(
                    Evidence(
                        ref=_set_ref(str(row.session_id), int(cast(Any, row.set_id))),
                        detail=(
                            f"single at {float(load):.1f} kg = "
                            f"{float(load) / reference_e1rm:.0%} of {reference_e1rm:.1f} kg e1RM"
                        ),
                        value=float(load),
                    )
                )

    details = {
        "rated_sets": int(len(rated)),
        "below_floor": below,
        "above_ceiling": above,
        "max_singles": singles,
    }
    if below or singles:
        return Evaluation(FAIL, rule.fail_code, tuple(evidence), (), details)
    return Evaluation(PASS, None, (), (), details)


def _e1rm_reference(scoped: pd.DataFrame) -> dict[str, float]:
    """Best e1RM per lift from multi-rep sets: the honest yardstick for a single."""
    if scoped.empty or "e1rm_kg" not in scoped:
        return {}
    usable = scoped[scoped["reps"].between(2, 8) & scoped["e1rm_kg"].notna()]
    if usable.empty:
        return {}
    return {str(k): float(v) for k, v in usable.groupby("exercise_id")["e1rm_kg"].max().items()}


# --- PRG-SPINE-001 ---------------------------------------------------------


def spinal_params(rule: Rule) -> dict[str, Any]:
    """Validated PRG-SPINE-001 params; YAML authoritative, fail-fast.

    The cap, band factors, costs and excluded patterns are policy
    (issue #96 PR B): a missing key is a config error, never a
    compiled default. Individual exercises absent from `costs` still
    fall back to their taxonomy `spinal_cost` — that coverage
    mechanism is methodology, not a default for the table itself.
    """
    params = rule.params or {}
    for key in ("cap", "set_factors", "intensity_factors", "costs", "excluded_patterns"):
        if key not in params or params[key] is None:
            raise ValueError(
                f"programme rules missing required key: PRG-SPINE-001.params.{key}"
            )
    for key in ("set_factors", "intensity_factors"):
        bands = params[key]
        if not bands:
            raise ValueError(f"programme rules PRG-SPINE-001.params.{key} is empty")
        for band in bands:
            for band_key in ("max", "factor"):
                if band_key not in band or band[band_key] is None:
                    raise ValueError(
                        f"programme rules missing required key: "
                        f"PRG-SPINE-001.params.{key}.{band_key}"
                    )
    return dict(params)


@predicate(WEEKLY_SPINAL_CAP)
def weekly_spinal_cap(
    document: RuleDocument, rule: Rule, context: RuleContext
) -> Evaluation:
    """Weighted sum of spinal cost per ISO week, capped.

    "Exposures" is ambiguous in the constitution; the weighted reading is ASSUMPTION-02 and
    is recorded in the rule's notes. Costs come from the rule document, falling back to the
    taxonomy's ordinal `spinal_cost` so a new exercise is covered by its own properties.
    """
    params = spinal_params(rule)
    cap = float(
        context.spinal_cap if context.spinal_cap is not None else params["cap"]
    )

    if context.derived_weekly is not None:
        per_week = dict(context.derived_weekly)
    else:
        sets = context.sets
        if sets.empty:
            return _unknown(["week.iso_week"], "no clean sets in the window")
        working = sets[sets["is_working_set"]]
        if working.empty:
            return _unknown(["set.is_working_set"], "no working sets in the window")
        per_week = weekly_spinal_costs(rule, context)

    if not per_week:
        # Complete input, zero exposure: that is a genuine pass, not an unknown.
        return Evaluation(PASS, None, (), (), {"weeks_with_spinal_work": 0, "cap": cap})

    evidence = []
    for week, data in sorted(per_week.items()):
        if data["cost"] > cap:
            breakdown = ", ".join(f"{ex} x{n}" for ex, n in sorted(data["exercises"].items()))
            evidence.append(
                Evidence(
                    ref=f"week:{week}",
                    detail=f"weighted spinal cost {data['cost']:g} > cap {cap:g} ({breakdown})",
                    value=float(data["cost"]),
                )
            )

    details = {
        "weeks_with_spinal_work": len(per_week),
        "cap": cap,
        "weighted_costs": {week: round(data["cost"], 2) for week, data in sorted(per_week.items())},
    }
    if evidence:
        return Evaluation(FAIL, rule.fail_code, tuple(evidence), (), details)
    return Evaluation(PASS, None, (), (), details)


# --- PRG-SCHED-001 ---------------------------------------------------------


@predicate("direct_erector_scheduling")
def direct_erector_scheduling(
    document: RuleDocument, rule: Rule, context: RuleContext
) -> Evaluation:
    """Direct erector work off the hinge day and never stacked with a hinge."""
    sets = context.sets
    if sets.empty:
        return _unknown(["session.session_type"], "no clean sets in the window")

    params = rule.params
    allowed_types = {
        str(t) for t in (params.get("allowed_session_types") or ("squat", "bench_squat"))
    }
    forbidden_patterns = {
        str(p) for p in (params.get("forbid_same_session_as_patterns") or ("hinge",))
    }
    date_by_session = {
        str(row.session_id): str(row.occurred_on)[:10]
        for row in context.sessions.itertuples(index=False)
    } if not context.sessions.empty else {}
    types_by_date: dict[str, set[str]] = {}
    if not context.sessions.empty:
        for row in context.sessions.itertuples(index=False):
            types_by_date.setdefault(str(row.occurred_on)[:10], set()).add(
                str(row.session_type)
            )
    day_type = {
        day: next(iter(types)) if len(types) == 1 else "mixed"
        for day, types in types_by_date.items()
    }

    evidence: list[Evidence] = []
    with_erector = 0
    # Grouping thousands of rows by day in pandas was the single slowest predicate in a
    # forecast. Sessions and exercise ids do not change between forecast entries, so build
    # the (day -> exercises) map once per call from distinct pairs instead.
    pairs = sets[["session_id", "exercise_id"]].drop_duplicates()
    by_day: dict[str, list[str]] = {}
    for session_id, exercise_id in pairs.itertuples(index=False):
        day = date_by_session.get(str(session_id), str(session_id))
        by_day.setdefault(day, []).append(str(exercise_id))
    entity = context.entity
    erector_ids = {
        eid for eid in sets["exercise_id"].astype(str).unique()
        if entity(eid).get("direct_erector", False)
    }
    hinge_ids = {
        eid for eid in sets["exercise_id"].astype(str).unique()
        if entity(eid).get("pattern") in forbidden_patterns
    }
    for day in sorted(by_day):
        ids = by_day[day]
        erector = [i for i in ids if i in erector_ids]
        if not erector:
            continue
        with_erector += 1
        hinged = [i for i in ids if i in hinge_ids]
        display = day_type.get(day, "unknown")
        ref = f"day:{day}"
        if hinged:
            evidence.append(
                Evidence(
                    ref=ref,
                    detail=(
                        f"direct erector work ({', '.join(erector)}) stacked with a hinge "
                        f"({', '.join(hinged)})"
                    ),
                )
            )
        elif display not in allowed_types and display != "unknown":
            evidence.append(
                Evidence(
                    ref=ref,
                    detail=(
                        f"direct erector work ({', '.join(erector)}) on {display}, "
                        f"allowed {sorted(allowed_types)}"
                    ),
                )
            )

    details = {"sessions_with_erector": with_erector, "violations": len(evidence)}
    if evidence:
        return Evaluation(FAIL, rule.fail_code, tuple(evidence), (), details)
    return Evaluation(PASS, None, (), (), details)


# --- PRG-EREC-001 ----------------------------------------------------------


@predicate("erector_dose_ramp")
def erector_dose_ramp(
    document: RuleDocument, rule: Rule, context: RuleContext
) -> Evaluation:
    """Dose ramp gated on two stable sessions with no symptom flare.

    Two inputs do not exist in the source data, so the honest answer is `unknown` with both
    named. The ramp logic below is complete and will run once the anchor (Q3) and the manual
    symptom input (Q4) are supplied.
    """
    params = rule.params
    missing: list[str] = []
    if context.symptom_flare is None:
        missing.append("symptom.flare")
    if context.block_week_index is None:
        missing.append("block.week_index")
    if missing:
        return _unknown(
            missing,
            "the erector ramp needs a block anchor and a symptom input, neither of which "
            "exists in the export",
        )

    assert context.block_week_index is not None
    week = int(context.block_week_index)
    phase = _ramp_phase(params, week)
    if phase is None:
        return _unknown(
            ["block.week_index"],
            f"week {week} is outside the configured ramp",
        )

    sessions = context.sessions
    required = int(params.get("stability_sessions_required", 2))
    session_days = (
        int(sessions["occurred_on"].nunique())
        if not sessions.empty and "occurred_on" in sessions
        else len(sessions)
    )
    if session_days < required:
        return _unknown(
            ["session.sets"],
            f"need {required} consecutive sessions to judge stability, have {session_days}",
        )

    erector = context.sets[
        context.sets["exercise_id"].map(
            lambda e: context.entity(str(e)).get("direct_erector", False)
        )
    ]
    if len(erector) == 0:
        return _unknown(["session.sets"], "no direct erector history to ramp from")

    recent = (
        erector.sort_values("date").groupby("date")["reps"].sum().tail(required)
    )
    stability_ok = len(recent) >= required and (recent.max() - recent.min()) <= 1
    details = {
        "week": week,
        "phase": phase.get("label"),
        "added_kg": phase.get("added_kg"),
        "set_delta": phase.get("set_delta"),
        "stability_sessions": int(len(recent)),
        "stable": bool(stability_ok),
        "symptom_flare": bool(context.symptom_flare),
    }
    evidence: tuple[Evidence, ...] = ()
    if context.symptom_on:
        evidence = (
            Evidence(
                ref=f"symptom:{context.symptom_on}",
                detail=f"pre-session back level {context.symptom_level}",
                value=float(context.symptom_level) if context.symptom_level is not None else None,
            ),
        )
    if context.symptom_flare or not stability_ok:
        return Evaluation(FAIL, rule.fail_code, evidence, (), details)
    return Evaluation(PASS, None, evidence, (), details)


def _band_factor(value: float | None, bands, default: float = 1.0) -> float:
    if value is None:
        return default
    for band in bands or ():
        limit = float(band.get("max", 1e9))
        if value <= limit:
            return float(band.get("factor", 1.0))
    return default


def _working_set_groups(working: pd.DataFrame) -> pd.DataFrame:
    """Project working sets into (week, session, exercise, intensity) columns once.

    The spinal cap is recomputed on every candidate build and in every weekly panel, and the
    previous row-wise loop spent most of that time boxing pandas scalars. Grouping in column
    space keeps the same arithmetic: count every working row, average load/e1RM only where both
    are recorded, and let a single missing ratio poison its group's mean.
    """
    if "iso_week" in working.columns:
        week = working["iso_week"].astype(object)
        blank = week.isna() | (week.astype(str).str.strip() == "")
        if bool(blank.any()):
            week = week.where(~blank, working["date"].map(iso_week))
    else:
        week = working["date"].map(iso_week)

    frame = pd.DataFrame({
        "week": week.astype(str).to_numpy(),
        "session_id": working["session_id"].astype(str).to_numpy(),
        "exercise_id": working["exercise_id"].astype(str).to_numpy(),
    })
    if "e1rm_kg" in working.columns and "load_kg" in working.columns:
        e1rm = pd.to_numeric(working["e1rm_kg"], errors="coerce")
        load = pd.to_numeric(working["load_kg"], errors="coerce")
        usable = ~((e1rm.eq(0)) | (load.eq(0)))
        frame["counts_intensity"] = usable.to_numpy(dtype=bool)
        frame["intensity"] = (load / e1rm).to_numpy(dtype=float)
    else:
        # A missing column is "not recorded": it must not contribute an intensity value.
        frame["counts_intensity"] = False
        frame["intensity"] = float("nan")
    return frame


def spinal_exposures(
    rule: Rule,
    context: RuleContext,
    extra: Iterable[tuple] = (),
) -> dict[str, dict[tuple[str, str], float]]:
    """week -> {(session_id, exercise_id): effective spinal_cost}.

    The base cost is ordinal. Set count and mean %e1RM apply bounded policy factors so five
    heavy sets do not cost the same as one, while a normal 4-5 set exposure stays near the
    old value. These factors are assumptions, not measured coefficients (LIM-14).
    """
    params = spinal_params(rule)
    costs = dict(params["costs"])
    costs.update(dict(context.spinal_costs or {}))
    excluded = {str(p) for p in params["excluded_patterns"]}
    set_factors = context.spinal_set_factors or params["set_factors"]
    intensity_factors = context.spinal_intensity_factors or params["intensity_factors"]

    exposures: dict[str, dict[tuple[str, str], float]] = defaultdict(dict)
    group_keys = ("week", "session_id", "exercise_id")

    def add(session_id: str, exercise_id: str, week: str,
            sets: int = 1, intensity: float | None = None) -> None:
        entity = context.entity(exercise_id)
        if not entity.get("high_fatigue_spinal", False):
            return
        if entity.get("pattern") in excluded:
            return
        base = costs.get(exercise_id, entity.get("spinal_cost"))
        if base is None:
            return
        factor = _band_factor(float(sets), set_factors, 1.0)
        factor *= _band_factor(intensity, intensity_factors, 1.0)
        exposures[week][(session_id, exercise_id)] = float(base) * factor

    if not context.sets.empty:
        working = context.sets[context.sets["is_working_set"]]
        if not working.empty:
            frame = _working_set_groups(working)
            grouped = frame.groupby(list(group_keys), sort=False, observed=True)
            # Set count is every working row; intensity averages only the rows that carry both
            # load and e1RM. `skipna=False` keeps one missing ratio poisoning its group's mean,
            # which is what the previous row-wise sum/len did.
            sizes = grouped.size()
            means = (
                frame[frame["counts_intensity"].to_numpy(dtype=bool)]
                .groupby(list(group_keys), sort=False, observed=True)["intensity"]
                .mean(skipna=False)
            )
            # A dict, not Series.get: the index is a MultiIndex, so every lookup rebuilt a
            # tuple and ran a binary search (~25k lookups across one resolver build).
            mean_by_key = dict(zip(means.index, means.to_numpy(), strict=False))
            for key, count in sizes.items():
                mean = mean_by_key.get(key)
                group_key = cast(tuple[Any, ...], key)
                add(
                    group_key[1], group_key[2], group_key[0], int(count),
                    None if mean is None or pd.isna(mean) else float(mean),
                )

    for entry in extra:
        session_id, exercise_id, when = entry[:3]
        sets = int(entry[3]) if len(entry) > 3 and entry[3] is not None else 1
        intensity = float(entry[4]) if len(entry) > 4 and entry[4] is not None else None
        add(str(session_id), str(exercise_id), iso_week(when), sets, intensity)
    return exposures


def weekly_spinal_costs(
    rule: Rule,
    context: RuleContext,
    extra: Iterable[tuple] = (),
) -> dict[str, dict[str, Any]]:
    """Per-week weighted cost and exercise mix, optionally including a proposed session."""
    return {
        week: {
            "cost": sum(items.values()),
            "exercises": Counter(exercise for (_session, exercise) in items),
        }
        for week, items in spinal_exposures(rule, context, extra).items()
    }


def _ramp_phase(params: Mapping[str, Any], week: int) -> Mapping[str, Any] | None:
    for phase in params.get("phases") or ():
        low, high = (int(v) for v in phase.get("weeks", (0, -1)))
        if low <= week <= high:
            return phase
    return None


# --- PRG-DP-001 ------------------------------------------------------------


@predicate("double_progression_decision")
def double_progression_decision(
    document: RuleDocument, rule: Rule, context: RuleContext
) -> Evaluation:
    """Hold the load until every comparable set reaches the top of its rep range.

    The decision needs a rep range per exercise, which lives with the day templates and is
    supplied by the prescription engine (phase 5). Until a range is present the rule is
    `unknown` rather than assuming one -- guessing "top of range" would invent a load.
    """
    exercises = document.scope_exercises(rule.scope) or ()
    params = rule.params
    window_sessions = int(rule.check_args.get("window_sessions", 4))
    min_rir = int(params.get("min_rir_at_top", 2))
    increments = params.get("increment_kg") or {}
    default_increment = float(increments.get("default", 2.5))
    per_exercise = increments.get("per_exercise") or {}

    if not context.rep_ranges:
        return _unknown(
            [f"rep_range.{e}" for e in exercises] or ["rep_range"],
            "no rep-range configuration is available; the prescription engine supplies it",
        )

    sets = context.sets
    if sets.empty:
        return _unknown(["set.reps"], "no clean sets in the window")

    decisions: dict[str, Any] = {}
    missing: list[str] = []
    for exercise_id in exercises:
        rep_range = context.rep_ranges.get(exercise_id)
        if rep_range is None:
            missing.append(f"rep_range.{exercise_id}")
            continue
        top = int(rep_range[1])
        history = sets[
            sets["exercise_id"].isin(
                exercises_mod.history_equivalents(
                    exercise_id, entities=context.entities
                )
            )
        ].sort_values(["date", "set_id"])
        if history.empty:
            # Never trained is not "unknown": there is simply nothing to progress yet. The
            # load fallback already handles it, and making the whole rule unknown because one
            # scoped variant has no history would hide every other lift's decision.
            continue
        # The decision looks at the last N sessions that actually contain the lift, so an
        # unchanged top set is not washed out by unrelated accessory days in between.
        session_order = list(dict.fromkeys(history["session_id"].astype(str)))
        recent_sessions = set(session_order[-window_sessions:])
        recent = history[history["session_id"].astype(str).isin(recent_sessions)]
        comparable = recent[
            recent["is_working_set"]
            & recent["rir"].notna()
            & ~recent["flags"].str.contains("REPS_TYPO", na=False)
        ]
        if comparable.empty:
            missing.append(f"set.reps.{exercise_id}")
            continue
        at_top = bool((comparable["reps"] >= top).all())
        effort_ok = bool((comparable["rir"] >= min_rir).all())
        increment = float(per_exercise.get(exercise_id, default_increment))
        decisions[exercise_id] = {
            "decision": "add_increment" if (at_top and effort_ok) else "hold_load",
            "increment_kg": increment,
            "sessions_considered": int(comparable["session_id"].nunique()),
        }

    if missing:
        return _unknown(missing, "rep range or comparable sets are missing", decisions=decisions)
    return Evaluation(PASS, None, (), (), {"decisions": decisions})

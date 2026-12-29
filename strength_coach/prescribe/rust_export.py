"""Export one Rust-resolver input document (issue #80) as JSON.

Production home of the exporter: the flagged Rust prescriber
(`prescribe.rust_prescriber`) builds the document in-process, and
`tools/export_resolver_input.py` is the CLI wrapper over this module.

The Rust experiment consumes a single resolved document: session, slots with
their finite candidate pools and per-candidate facts, constraints and
settings. This script is the adapter that resolves those facts from the real
database and config, reusing the production gather/template/collections code
paths so the document cannot quietly disagree with what the Python resolver
would see:

* template, policy, collections, pattern registry, slot roles,
  permitted patterns and raw pools come from `prescribe.generator` (the same
  private helpers `candidate_pools` uses; a tool reusing them is preferable to
  a second copy of the pool rules drifting apart);
* dwell counters, last-used dates and previous slot choices come
  through `StoreView`; safety facts travel as raw bounded rows plus
  resolved policy in the `safety` block (schema v19, issue #98 PR 2)
  and are derived by the core — the exporter still computes the
  known-as-of injury signal for the under-MEV blocked-region fact
  only (PR 4);
* spinal cap/spent come from the feature settings and the authoritative
  weekly spinal rule; volume target/done/band from the weekly panel;
* the e1RM basis per candidate is the production load-base selector
  (`features.e1rm_source.select_load_base`) over the rule context, with the
  engine's continuity-aware decay restated (gap >= 28 days: no decay, the
  continuity modifier owns that absence instead);
* P1 selection facts are resolved the same way: previous choice with its
  taxonomy facts, lift-group family (`summary.LIFT_GROUPS`), materialised
  volume-target key and primary muscles. Exposure inputs, top-set
  eligibility facts and the continuity gap/anchor are core-derived
  (issue #98 PR 1) from raw facts; suitability/veto/injury/pattern/
  back-flare facts and the per-lift ceiling are core-derived
  (issue #98 PR 2) from the raw `safety` rows/policy.

Pools are the *raw* pools (derived collection members, canonical order), including
candidates the Python eligibility layer would exclude: the facts that exclude
them travel with each candidate so the Rust core owns eligibility and can
report every exclusion in its diagnostics. Suggestion-only filtering is
adapter work and is not applied here; an unrated candidate simply has
no suitability row and the eligibility settings say what that means.

Amendment substitution/addition (issue #88 part B) reuses this exporter
with a `ForcedSlot`: one appended `swap-<order>` slot whose only
candidate is the athlete-chosen exercise, its facts resolved through
the same machinery (it joins `all_candidates` even when no template
pool holds it). The prescriber prunes the document to that slot and
neutralises the session constraints before running the CLI, so a
forced pick is load-solved by the core, never re-selected.

The database is opened read-only (`mode=ro`, `PRAGMA query_only=ON`) and
nothing is written. The output contains real history-derived facts when run
against the real database: write it to a local file, never commit it.
Committed fixtures under `rust/fixtures/` are synthetic.

Performance (issue #80, exporter optimisation): the document is
byte-identical to the unoptimised export for the same inputs. The
history frame is bounded to the e1RM window (the load-base selector
discards older sets, spinal spent needs only the current week, and
enrichment is per-row), e1RM overrides/withdrawals are read directly
instead of gathering every derived input, and per-candidate work
groups sets/overrides by exercise once. Config/taxonomy/demand
documents reuse the existing stamp-keyed in-process caches
(`config_io`, `exercises.taxonomy`, `demands.effective_document`:
mtime+size key, so an edited file is re-read on the next export in a
long-lived server process); nothing history-derived is cached across
exports, so a new session/rating/override is visible immediately.

Known stubs (also in rust/README.md):

* `settings.node_budget` comes from the profile setting
  `rust_resolver.node_budget` (web UI: Settings → Resolver → Rust
  resolver section; the committed default lives in
  `config/settings-defaults.v1.yaml`) and can be overridden with
  `--node-budget`. No budget value is compiled in here.
* Spinal arithmetic is scaled (PRG-SPINE-001, issue #105 item 2):
  candidate `spinal_cost` is the base cost (0.0 when known not to
  count, null when it counts but unknown); selection charges base
  x set-count band factor x intensity band factor, aggregated per
  distinct exercise, and `constraints.spinal.spent` is this week's
  scaled cost from the rule's own function. Band factors are YAML
  policy (`PRG-SPINE-001.params`, web-UI `spinal.override`),
  supplied in the document, fail-fast when missing.
* Modifier facts (issue #88): flare level from dated symptom state,
  flare/continuity constants from thresholds and warm-up/time config.
  Readiness is retired (DEC-READINESS-25) and has no field. Issue #98
  PR 1 exports raw calendar facts (block anchor, block-window session/
  measured dates, active break intervals, last session, competition
  date) plus the competition settings; the core derives the block week,
  the continuity gap/anchor (session date, last-used date, basis) and
  competition taper/peak (taper blocks top-set structure only, peak sets
  top RIR 1 — Python has no taper load multiplier).
* Load reduction (schema v7, issue #96 PR A): the injury ceiling and
  per-lift component scores are resolved here per candidate (injury
  signal + YAML link table/`load_ceiling`, history components with
  the VBT calibration), the factor bands/weights/threshold travel in
  `settings.load_adjustment` from `thresholds.v1.yaml`, and the
  deload prescription constants travel in `deload.config` from the
  profile-resolved `deload.v1.yaml`. The deload *decision* itself is
  a request fact the adapter stamps (`rust_prescriber.export_document`:
  scheduled/reactive/scope/acceptance stay adapter-side, derivation
  in core is issue #98); the exporter alone emits applied/suggestion
  null. The core owns the arithmetic, so no Python injury/per-lift/
  deload reducer runs flag-on and nothing can double-apply. The
  history frame is bounded to the e1RM window, so a lift whose last
  session predates it exports neutral components where the flag-off
  full-history compute might still see them; continuity owns the
  return-after-gap reduction for those lifts.
* Role-quality policy (since schema v5, issue #88): role priority, criterion
  order, thresholds and ordinal class values are exported from
  `resolver-role-quality.v1.yaml` via `RoleQualityConfig`, so a config
  edit moves the Rust comparison exactly as it moves Python's; the
  core compiles in no class value, and neither does this exporter
  (the config layer's defensive defaults for old documents aside).
* Programme shaping (schema v6, issue #96; derivation schema v18,
  issue #98 PR 1): raw DUP policy (`undulation`: YAML cycle/schemes/
  allowlists/fallbacks) and calendar facts are exported; the core
  derives the block week, cycle week, session plan and per-slot
  scheme/fallback/exclusion/override/warning facts, then applies them
  and solves loads/top-set at final reps. A missing key or unknown
  scheme fails the export, never a code default. Power and forced slots
  never undulate. Under-MEV landmark facts are judged here over the
  configured multi-week window (declared-break reset weeks and
  injury-blocked groups included, same helpers the Python reducer
  uses); the core owns the obligation to add the set.
* Back-flare, load-stack cap and trims (schema v8, issue #96 PR B):
  the per-candidate back-flare policy (shared resolver with the
  flag-off engine), bodyweight flag and e1RM decay factor, the
  dated-state flare level/date with the thresholds erector dose, the
  automatic load-stack floor, and the exposure/MRV/spinal trim facts
  (profile opt-in + exposure report, landmark MRVs + prior-7-day
  counts, PRG-SPINE-001 band factors + prior week cost) are resolved
  here from YAML/history; the core owns the hold/dose, the cap and
  the trim arithmetic, so no Python back-flare/stack/trim reducer
  runs flag-on. Missing YAML keys fail the export (fail-fast).
* Technique/minimum/time fit (schema v9, issue #96 PR C): the
  technique-throttle and minimum-session YAML constants (always
  supplied, missing keys fail the export), the profile's required
  time target, the top-set protect setting, and per-candidate
  supplied-load class / direct-erector / PRG-RIR-001 window /
  rounding-increment facts are resolved here; request state
  (technique scope, minimum target) is stamped by the prescriber.
  The core owns all three stages, so no Python technique/minimum/
  time-fit reducer runs flag-on. Accessory-only minimum shaping
  remains unsupported flag-on (the shaping constants travel in
  the document, the shape does not).
* Typed policy facts (schema v10): judged facts are stamped typed
  (flare severity from `domain.symptoms`, the one mild/full
  boundary; dose ceiling kind; signal/scope/quality enums;
  class-scale tolerance `None` where a scale has none) so the core matches judgements instead of decoding raw
  levels, strings or 0.0 sentinels with its own literals.
* Typed RIR (schema v11): absolute RIR targets/floors/caps/windows
  are emitted as plain integers only after fail-fast validation
  against the working scale 0..=5 (`domain.rir`); a value above
  it is malformed configuration, never emitted for the core to
  reject. Warm-ups state their kind in the output document
  (`"warm_up"`); the stored RIR 6 sentinel (DEC-RIR-01/05) is
  stamped downstream at the storage boundary only.
* Continuity calibration (schema v14, issues #104/#105): the
  calibrated return factor per gap band is judged here from the
  full clean-set history (first return e1RM / pre-gap e1RM per
  lift, bootstrap interval, YAML gates from the profile-resolved
  `continuity-calibration.v1.yaml`, fail-fast on a missing key)
  and stamped as a typed fact in `modifiers.continuity_calibration`
  with its evidence (n, median, interval, status/reason) and the
  gates it was judged against. The core applies calibrated-else-
  fixed per candidate gap (short band included), the RIR bump on
  every load path, and the bodyweight set loss; no separate
  continuity reducer runs flag-on. The history read is a minimal
  working-set frame through the production `derived.add_e1rm`
  transform, not the bounded exporter frame: returns older than
  the e1RM window are exactly the evidence calibration needs.
* Power policy: a forced slot is power work exactly when its pattern's
  `power_patterns` list in `config/patterns.v1.yaml`, and its quality-stop
  wording is that document's `quality_stop_default`. No pattern set or
  wording is compiled in here.

    python tools/export_resolver_input.py --db /path/to/coach.db \
        --date 2027-01-04 --session-type squat --out /tmp/resolver-input.json
    python tools/export_resolver_input.py --db ... --date ... \
        --session-type hinge --seed 42   # optional: pin the dwell draw
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import sqlite3
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from strength_coach.domain.athlete_state import SUITABILITY_DEFAULTS
from strength_coach.domain.rir import classify as classify_rir
from strength_coach.domain.rir import require_working_rir
from strength_coach.features import (
    breaks as breaks_feature,
)
from strength_coach.features import (
    continuity_calibration,
    e1rm_decay,
    e1rm_source,
    injury_signal,
    lift_adjustment,
    vbt_calibration,
    volume,
)
from strength_coach.features import demands as demands_feature
from strength_coach.features import (
    derived as derived_feature,
)
from strength_coach.features import (
    exposure as exposure_feature,
)
from strength_coach.prescribe import (
    generator,
    role_quality,
    selection_tax,
    summary,
    templates,
    volume_budget,
)
from strength_coach.prescribe import (
    minimum_session as minimum_session_mod,
)
from strength_coach.prescribe import (
    schemes as schemes_mod,
)
from strength_coach.prescribe import (
    technique_throttle as technique_throttle_mod,
)
from strength_coach.prescribe.config import Thresholds
from strength_coach.prescribe.inputs import override_in_force
from strength_coach.prescribe.store_view import StoreView
from strength_coach.rules import RuleContext
from strength_coach.rules import loader as rules_loader
from strength_coach.rules import registry as rules_registry
from strength_coach.utils import exercises

#: Input-document schema version this exporter writes. Mechanism, not
#: policy: it names the wire format the Rust core and the validity
#: checker are built for, and an unknown version is rejected, never
#: guessed (see docs/technical/methodology/RUST-RESOLVER-AS-IMPLEMENTED.md).
SCHEMA_VERSION = 19


def _working_rir(value: Any, where: str) -> int:
    """An absolute RIR target/floor/cap for the document, fail-fast.

    Schema v11 types these fields as working RIR (0..=5, plain
    integers on the wire): a value above the scale is not an
    effort target and the core rejects it at decode, so the
    exporter refuses to emit it and names the source instead.
    Deltas (bumps/adds) are distances and do not pass through
    here. Ints are emitted unchanged for valid values.
    """
    return require_working_rir(value, where)


def _optional_working_rir(value: Any, where: str) -> int | None:
    """`_working_rir` for a nullable target (`None` stays `None`)."""
    return None if value is None else _working_rir(value, where)


@dataclass(frozen=True)
class ForcedSlot:
    """One athlete-chosen exercise an amendment must resolve (issue #88 B).

    The shape (sets/reps/RIR/rest/essential) is the amended item's own
    shape, carried across exactly as the Python substitution path
    carries it; only the exercise changes. `order_index` is the plan
    identity, so the exported slot id is `swap-<order_index>`, matching
    the Python path's synthetic slot id.
    """

    exercise_id: str
    order_index: int
    sets: int
    reps_low: int
    reps_high: int
    rir_target: int | None
    rest_s: int | None
    essential: bool

    @property
    def slot_id(self) -> str:
        return f"swap-{int(self.order_index)}"


# First-match index over the code constant `summary.LIFT_GROUPS`, built
# once at import: the constant cannot change inside a process, so there
# is nothing to invalidate (a code change is a process restart).
_LIFT_GROUP_FAMILY: dict[str, str] = {}
for _label, _members in summary.LIFT_GROUPS:
    for _member in _members:
        _LIFT_GROUP_FAMILY.setdefault(_member, _label)


def _scale_document(scale: Any) -> dict[str, Any]:
    return {
        "classes": {str(k): int(v) for k, v in scale.classes.items()},
        "missing": int(scale.neutral),
        # Typed absence (schema v10): tolerance exists only on the
        # volume scales; other scales stamp null, never a 0.0
        # filler the core would have to decode as not-applicable.
        "tolerance": None if scale.tolerance is None else float(scale.tolerance),
    }


def _role_quality_settings(config: Any) -> dict[str, Any]:
    """Role-quality policy document from the parsed config (since schema v5).

    Every threshold/class the core compares with is supplied here from
    `resolver-role-quality.v1.yaml` via `RoleQualityConfig` — including
    the specificity neutral (`specificity.missing`) and the exposure
    ordinal classes (`exposure.classes`), which this exporter used to
    restate as literals. Specificity stamps `tolerance: null`
    (schema v10): tolerance is only meaningful for the volume
    scales, and absence is typed, never a 0.0 filler.
    """
    return {
        "role_priority": [str(role) for role in config.role_priority],
        "criteria": {
            role: [str(c) for c in config.criteria[role]]
            for role in ("main", "secondary", "accessory")
        },
        "specificity": {
            "classes": {
                str(k): int(v) for k, v in config.specificity.items()
            },
            "missing": int(config.specificity_missing),
            "tolerance": None,
        },
        "exposure": {
            "heavy_band": float(config.heavy_band),
            "e1rm_full_days": int(config.e1rm_full_days),
            "e1rm_partial_days": int(config.e1rm_partial_days),
            "full": int(config.exposure_classes["full"]),
            "partial": int(config.exposure_classes["partial"]),
            "below_band": int(config.exposure_classes["below_band"]),
            "missing": int(config.exposure_classes["missing"]),
        },
        "suitability": {
            "explicit_positive": int(config.suitability_positive),
            "unrated": int(config.suitability_unrated),
            "eligible_with_caution": int(config.suitability_caution),
        },
        "complementarity": _scale_document(config.complementarity),
        "volume_usefulness": _scale_document(config.volume_usefulness),
        "redundancy": _scale_document(config.redundancy),
        "coverage": _scale_document(config.coverage),
        "productive_volume": _scale_document(config.productive_volume),
        "stimulus_to_fatigue": _scale_document(config.stimulus_to_fatigue),
        # Supplied exactly as configured: an empty axis list means no
        # mandatory-axis fatigue side, as in Python's evaluator; the
        # exporter must not invent axes the YAML removed.
        "tax_mandatory_axes": {
            "essential": [
                str(axis)
                for axis in config.tax_mandatory_axes.get("essential") or ()
            ],
            "accessory": [
                str(axis)
                for axis in config.tax_mandatory_axes.get("accessory") or ()
            ],
        },
    }


def _lift_group_family(exercise_id: str) -> str | None:
    """Lift-group family label (`summary.LIFT_GROUPS`), if grouped."""
    return _LIFT_GROUP_FAMILY.get(exercise_id)


def _previous_choice(
    exercise_id: str | None, *, taxonomy: Mapping[str, Any], registry: Any
) -> dict[str, Any] | None:
    """Previous performed choice with the facts specificity compares."""
    if not exercise_id:
        return None
    entity = taxonomy.get(exercise_id, {})
    pattern = entity.get("pattern")
    pattern = str(pattern) if pattern else None
    return {
        "exercise_id": exercise_id,
        "pattern": pattern,
        "lift_group_family": _lift_group_family(exercise_id),
        "volume_target_key": volume.volume_target_key(pattern) if pattern else None,
        "primary_muscles": [str(m) for m in entity.get("primary_muscles") or []],
    }


def _undulation_config(view: StoreView) -> dict[str, Any]:
    """Raw DUP policy for the core (schema v18, issue #98 PR 1).

    YAML/profile values only. The core derives the block week, cycle week,
    per-slot scheme/fallback/exclusion/override/warning facts and the
    per-scheme top-set RIRs from these; no cycle or scheme decision is made
    here.
    """
    undulation = view.features.undulation
    schemes = schemes_mod.Schemes.from_document(view.config.schemes)
    return {
        "enabled": bool(undulation.enabled),
        "cycle_weeks": int(undulation.cycle_weeks),
        "weeks": [
            {
                "week": int(week),
                "plan": [
                    {"layer": str(layer), "scheme_name": str(name)}
                    for layer, name in plan.items()
                ],
            }
            for week, plan in sorted(undulation.weeks.items())
        ],
        "schemes": {
            str(name): {
                "reps_low": int(scheme.reps_low),
                "reps_high": int(scheme.reps_high),
                "exclude": [str(value) for value in scheme.exclude],
            }
            for name, scheme in sorted(schemes.schemes.items())
        },
        "main_only_schemes": sorted(schemes.main_only_schemes),
        "fallback_main": str(undulation.fallback_main),
        "fallback_accessory": str(undulation.fallback_accessory),
        "maximal_hinge_scheme": str(schemes.maximal_hinge_scheme),
        "maximal_hinge_allowed": bool(view.features.maximal_hinge_allowed),
        "maximal_hinge_exercise_ids": sorted(schemes.maximal_hinge_exercise_ids),
        "hinge_warning_patterns": sorted(schemes.maximal_hinge_warning_patterns),
    }


def _calendar_facts(
    view: StoreView,
    *,
    for_date: str,
    profile: Mapping[str, Any],
    thresholds: Thresholds,
) -> dict[str, Any]:
    """Raw calendar facts for core block-week/competition derivation (v18)."""
    anchor_raw = profile.get("block_start_date")
    anchor = str(anchor_raw)[:10] if anchor_raw else None
    session_dates: list[str] = []
    measured_dates: list[str] = []
    break_intervals: list[dict[str, str]] = []
    if anchor:
        session_dates = [
            str(value)[:10]
            for value in view.session_dates(start=anchor, end=for_date)
        ]
        measured_dates = [
            str(value)[:10]
            for value in view.measured_override_dates(anchor, for_date)
        ]
        for item in sorted(
            (
                item
                for item in breaks_feature.breaks_from_rows(view.declared_breaks())
                if not item.cancelled
                and item.ends_on >= anchor
                and item.starts_on <= for_date
            ),
            key=lambda value: (value.starts_on, value.ends_on, value.break_id),
        ):
            break_intervals.append(
                {
                    "starts_on": max(item.starts_on, anchor),
                    "ends_on": min(item.ends_on, for_date),
                }
            )
    competition_raw = profile.get("competition_date")
    return {
        "block_start_date": anchor,
        "last_session_date": view.last_session_before(before=for_date),
        "session_dates": session_dates,
        "measured_override_dates": measured_dates,
        "break_intervals": break_intervals,
        "competition_date": str(competition_raw) if competition_raw else None,
        "long_gap_days": int(thresholds.continuity_long_days),
    }


def _spinal_base_cost(
    exercise_id: str,
    *,
    entity: Mapping[str, Any],
    costs: Mapping[str, float],
    excluded_patterns: Any,
) -> float | None:
    """Base spinal cost for one exercise (scaled in core).

    0.0 when known not to count towards the cap (not high-fatigue-spinal,
    or an excluded pattern — the same gates the Python weekly rule uses);
    the base cost when it counts; None when it counts but no base cost is
    known, which the core must never read as zero.
    """
    if not entity.get("high_fatigue_spinal", False):
        return 0.0
    if entity.get("pattern") in (excluded_patterns or ()):
        return 0.0
    base = costs.get(exercise_id, entity.get("spinal_cost"))
    return float(base) if base is not None else None





def _continuity_band_fact(
    estimate: continuity_calibration.BandEstimate,
    config: continuity_calibration.CalibrationConfig,
) -> dict[str, Any]:
    """One band estimate as the typed schema-v14 fact.

    The calibration estimate's `ok` splits into the three outcomes the
    core/checker distinguish: applied (factor replaces fixed),
    relax-blocked (model above fixed, relaxation off) and
    equals-fixed. Every other status keeps fixed and carries no
    factor, so the core can never apply an under-powered band.
    Median/interval travel at full precision: the checker
    re-derives the factor from them and the supplied gates.
    """
    if estimate.applied:
        status = "applied"
    elif estimate.status != "ok":
        status = estimate.status
    elif (
        not config.allow_relax_fixed
        and estimate.median is not None
        and estimate.median > estimate.fixed
    ):
        status = "relax_blocked"
    else:
        status = "equals_fixed"
    return {
        "status": status,
        "factor": float(estimate.factor) if estimate.applied else None,
        "n": int(estimate.n),
        "median": None if estimate.median is None else float(estimate.median),
        "ci_low": None if estimate.low is None else float(estimate.low),
        "ci_high": None if estimate.high is None else float(estimate.high),
        "reason": str(estimate.reason),
    }


def _continuity_calibration_fact(
    conn: sqlite3.Connection,
    view: StoreView,
    thresholds: Thresholds,
    taxonomy: Mapping[str, Any],
    for_date: str,
) -> dict[str, Any]:
    """Calibrated return factors judged from completed returns.

    Same compute the flag-off continuity stage runs
    (`features.continuity_calibration.compute` over the full
    history, profile-resolved YAML config), so flag-on and
    flag-off calibrate identically; only the application moves
    into the core. The frame is the minimal working-set history
    through the production e1RM transform — the exporter's
    bounded frame would truncate exactly the older returns the
    long band is estimated from.
    """
    import pandas as pd

    config = view.features.continuity
    rows = conn.execute(
        "SELECT s.exercise_id, s.occurred_on, s.load_kg, s.load_basis,"
        " s.reps, s.rir, s.is_working_set"
        " FROM clean_set s JOIN raw_row r ON r.raw_id = s.raw_id"
        " JOIN session sess ON sess.session_id = s.session_id"
        " WHERE s.voided = 0 AND sess.voided = 0"
        " AND NOT EXISTS (SELECT 1 FROM clean_set child"
        " WHERE child.supersedes_id = s.set_id)"
        " AND s.is_working_set = 1 AND s.occurred_on <= ?"
        " ORDER BY s.occurred_on, s.set_id",
        (for_date,),
    ).fetchall()
    if rows:
        frame = pd.DataFrame(
            [dict(row) for row in rows]
        ).rename(columns={"occurred_on": "date"})
        frame["date"] = pd.to_datetime(frame["date"])
        frame["is_working_set"] = frame["is_working_set"].astype(bool)
        frame["total_load_kg"] = frame["load_kg"]
        frame["rir_class"] = frame["rir"].map(
            lambda value: classify_rir(
                None if pd.isna(value) else float(value)
            ).klass
        )
        frame = derived_feature.add_e1rm(frame, taxonomy)
    else:
        frame = pd.DataFrame(
            columns=["date", "exercise_id", "e1rm_kg", "is_working_set"]
        )
    calibration = continuity_calibration.compute(
        frame,
        short_days=thresholds.continuity_short_days,
        medium_days=thresholds.continuity_medium_days,
        long_days=thresholds.continuity_long_days,
        medium_multiplier=thresholds.continuity_medium_multiplier,
        long_multiplier=thresholds.continuity_long_multiplier,
        config=config,
    )
    return {
        "bands": {
            band: _continuity_band_fact(calibration.bands[band], config)
            for band in ("short", "medium", "long")
        },
        "n_total": int(calibration.n_total),
        "confidence": float(config.confidence),
        "enabled": bool(config.enabled),
        "apply": bool(config.apply),
        "min_returns_per_band": int(config.min_returns_per_band),
        "min_total_returns": int(config.min_total_returns),
        "max_ci_width": float(config.max_ci_width),
        "factor_floor": float(config.factor_floor),
        "allow_relax_fixed": bool(config.allow_relax_fixed),
    }


def _candidate(
    exercise_id: str,
    *,
    view: StoreView,
    registry: Any,
    tax_config: selection_tax.TaxConfig,
    demand_catalogue: demands_feature.DemandCatalogue,
    thresholds: Thresholds,
    dwell_counts: Mapping[str, int],
    last_used: Mapping[str, str],
    e1rm_basis: Mapping[str, Any] | None,
    slot: Any,
    stimulus_rating: int | None,
    spinal_costs: Mapping[str, float],
    spinal_excluded_patterns: Any,
    load_adjustment: Mapping[str, Any],
    decay_factor: float,
    load_evidence: Mapping[str, Any],
    rir_window: Mapping[str, Any] | None,
    forced_hold: bool = False,
) -> dict[str, Any]:
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    entity = taxonomy.get(exercise_id, {})
    pattern = entity.get("pattern")
    pattern = str(pattern) if pattern else None
    tax = tax_config.for_exercise(exercise_id)
    load_fact = _load_fact(
        slot=slot,
        entity=entity,
        e1rm_basis=e1rm_basis,
        evidence=load_evidence,
        increment_kg=float(thresholds.increment_for(exercise_id)),
        forced_hold=forced_hold,
    )
    return {
        "exercise_id": exercise_id,
        "pattern": pattern,
        "lift_group_family": _lift_group_family(exercise_id),
        "volume_target_key": volume.volume_target_key(pattern) if pattern else None,
        "primary_muscles": [str(m) for m in entity.get("primary_muscles") or []],
        "main_lift": bool(entity.get("main_lift")),
        "primary_compound": bool(entity.get("primary_compound")),
        "loadable": bool(entity.get("loadable")),
        "time_based": bool(entity.get("time_based")),
        "spinal_cost": _spinal_base_cost(
            exercise_id,
            entity=entity,
            costs=spinal_costs,
            excluded_patterns=spinal_excluded_patterns,
        ),
        "selection_tax": tax.as_dict() if tax is not None else None,
        "demands": {
            dimension: claim["level"]
            for dimension, claim in demand_catalogue.profile(exercise_id).items()
        },
        "dwell_count": int(dwell_counts.get(exercise_id, 0)),
        # Taxonomy boolean properties that hold (schema v19):
        # injury link clauses and the back-flare scope match on
        # these names in the core.
        "taxonomy_flags": sorted(
            str(key) for key, value in entity.items() if value is True
        ),
        "last_choice_date": last_used.get(exercise_id),
        "e1rm_basis": e1rm_basis,
        "load_increment_kg": (
            thresholds.increment_for(exercise_id) if entity.get("loadable") else None
        ),
        "stimulus_rating": stimulus_rating,
        # Per-lift component facts; the injury ceiling is
        # core-derived from the raw safety rows (schema v19).
        "load_adjustment": dict(load_adjustment),
        "bodyweight": bool(entity.get("bodyweight_type")),
        "decay_factor": float(decay_factor),
        # Typed load fact (schema v15, issue #105): shape +
        # evidence from full clean-set history. The core
        # validates it, recomputes the base load and applies
        # every modifier; no load bypasses that validation.
        "load_fact": load_fact,
        "direct_erector": bool(entity.get("direct_erector")),
        "rir_window": (
            {
                "min": _working_rir(rir_window["min"], "rir_window.min"),
                "max": _working_rir(rir_window["max"], "rir_window.max"),
            }
            if rir_window
            else None
        ),
        "rounding_increment_kg": float(thresholds.increment_for(exercise_id)),
    }

def _e1rm_bases(
    view: StoreView,
    context: RuleContext,
    thresholds: Thresholds,
    exercise_ids: list[str],
    for_date: str,
) -> tuple[dict[str, dict[str, Any] | None], dict[str, float]]:
    """Production load-base selection per candidate; unknown stays null.

    Also returns the per-candidate decay factor the estimate applied
    (1.0 when undecayed or no basis): the core's load-stack cap
    judges the cumulative factor, and decay is part of it only for
    an e1RM-sourced slot with a basis, exactly as the builder's
    `load_factor` recorded it flag-off.

    Only the override/withdrawal rows are read here. Gathering every
    derived input (the previous implementation) also loaded the full
    clean-set history, exposure report, injury signal, settings state
    and training days, then discarded all of it.

    Sets, overrides and withdrawals are grouped by exercise once, and
    the selector receives only the candidate's history-equivalent
    rows: it filters to exactly those rows itself, so the estimate is
    unchanged, but it no longer copies/scans the whole frame (and
    re-parses its date column) for every candidate. Row order is the
    frame's original order.
    """
    overrides_by_exercise: dict[str, list[Mapping[str, Any]]] = {}
    for row in view.e1rm_overrides():
        overrides_by_exercise.setdefault(str(row["exercise_id"]), []).append(row)
    withdrawals_by_exercise: dict[str, list[Mapping[str, Any]]] = {}
    for row in view.e1rm_override_withdrawals():
        withdrawals_by_exercise.setdefault(str(row["exercise_id"]), []).append(row)

    # `exercises.history_equivalents` restated as one reverse index
    # over the taxonomy, preserving its order (self, then equivalents
    # in taxonomy order) instead of scanning every entity per candidate.
    entities = (
        view.taxonomy.entities
        if view.taxonomy is not None
        else exercises.taxonomy().entities
    )
    equivalents_of: dict[str, list[str]] = {}
    for candidate, props in entities.items():
        target = props.get("history_equivalent_of")
        if isinstance(target, str):
            equivalents_of.setdefault(target, []).append(candidate)

    sets = context.sets
    positions_by_exercise: dict[str, list[int]] = {}
    if not sets.empty and "exercise_id" in sets.columns:
        for position, exercise_id in enumerate(sets["exercise_id"]):
            positions_by_exercise.setdefault(str(exercise_id), []).append(position)

    def decay(age_days: float) -> float:
        # Restated from prescribe.engine._e1rm_decay: a gap of 28+ days is
        # owned by the continuity modifier, so the basis does not also decay.
        if context.gap_days is not None and context.gap_days >= 28:
            return 1.0
        return e1rm_decay.factor(age_days, context.decay)

    bases: dict[str, dict[str, Any] | None] = {}
    decays: dict[str, float] = {}
    for exercise_id in exercise_ids:
        equivalents = (exercise_id, *equivalents_of.get(exercise_id, ()))
        if positions_by_exercise:
            positions = sorted(
                position
                for equivalent in equivalents
                for position in positions_by_exercise.get(equivalent, ())
            )
            candidate_sets = sets.iloc[positions]
        else:
            candidate_sets = sets
        estimate = e1rm_source.select_load_base(
            candidate_sets,
            exercise_id=exercise_id,
            for_date=for_date,
            window_days=thresholds.e1rm_window_days,
            robust_window_days=thresholds.e1rm_robust_window_days,
            source=thresholds.e1rm_source,
            override=override_in_force(
                overrides_by_exercise.get(exercise_id, ()),
                withdrawals_by_exercise.get(exercise_id, ()),
                exercise_id,
                for_date,
            ),
            decay_factor=decay,
            history_equivalents=equivalents,
        )
        bases[exercise_id] = (
            None
            if estimate is None
            else {
                "kg": float(estimate.kg),
                "quality": str(estimate.quality),
                "age_days": estimate.age_days,
                "selector": str(estimate.selector),
            }
        )
        decays[exercise_id] = (
            float(estimate.decay)
            if estimate is not None and estimate.decayed
            else 1.0
        )
    return bases, decays


def _dwell_counts_as_of(
    conn: sqlite3.Connection, *, before_date: str, target: int
) -> dict[str, int]:
    """Dwell counters reconstructed as of a date, not current state.

    The stored counter is mutable current state: exporting a past
    session with today's counters lets later training cap pools that
    were open then (the same current-state leak as injury, issue #80
    P3). The counter's rule is reconstructable from history — one
    increment per completed training day with a working set, wrapping
    to 0 at the target — so count distinct working days strictly
    before the date, modulo the target. Exact while the target is
    unchanged and no counter was hand-edited; a hand edit or target
    change is not recoverable from history and remains a caveat.
    """
    target = max(1, int(target))
    rows = conn.execute(
        """
        SELECT exercise_id, COUNT(DISTINCT occurred_on) AS days
          FROM clean_set
         WHERE occurred_on < ? AND is_working_set = 1 AND voided = 0
           AND NOT EXISTS (
               SELECT 1 FROM session sess
                WHERE sess.session_id = clean_set.session_id
                  AND sess.voided = 1
           )
           AND NOT EXISTS (
               SELECT 1 FROM clean_set child
                WHERE child.supersedes_id = clean_set.set_id
           )
         GROUP BY exercise_id
        """,
        (str(before_date),),
    ).fetchall()
    return {
        str(row["exercise_id"]): int(row["days"]) % target for row in rows
    }



def _forced_slot_document(
    forced: ForcedSlot,
    *,
    view: StoreView,
    taxonomy: Mapping[str, Any],
    registry: Any,
    tax_config: selection_tax.TaxConfig,
    demand_catalogue: demands_feature.DemandCatalogue,
    thresholds: Thresholds,
    dwell_counts: Mapping[str, int],
    last_used: Mapping[str, str],
    e1rm_basis: Mapping[str, Any] | None,
    stimulus_rating: int | None,
    spinal_costs: Mapping[str, float],
    spinal_excluded_patterns: Any,
    load_adjustment: Mapping[str, Any],
    decay_factor: float,
    load_evidence: Mapping[str, Any],
    rir_window: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The appended amendment slot: one forced candidate, amend shape.

    Role is `main` for an essential item and `accessory` otherwise, so
    the core's flare modifier (main/spinal) and warm-up essential gate
    see the same importance the amended item carried. The permitted
    pattern is the candidate's own pattern by construction — the
    athlete chose this exercise, so pattern permission is not a
    selection question; pattern-disabled still excludes (candidate
    fact). There is no previous choice: dwell/specificity have nothing
    to compare a forced pick against.

    Load source: bodyweight work stays bodyweight; any other loadable
    exercise is e1RM-sourced, essential or not — a substitution the
    athlete asked for gets the same load solving a main lift gets; a
    non-loadable, non-bodyweight exercise keeps double-progression.
    Power patterns (listed in `power_patterns` in `config/patterns.v1.yaml`,
    via the registry) carry no RIR in the scheme, whatever shape was
    carried across (DEC-POWER-02), and the scheme's quality-stop
    wording is the registry document's `quality_stop_default`.
    The candidate carries the typed load fact for its shape
    (bodyweight, power/quality-stop, double progression held at
    the prior load in an amendment, time-based, not-loadable,
    latest-load reuse or explicit unknown — schema v15), which
    the core validates and applies modifiers to; the scheme facts
    state the shape honestly rather than dressing it as e1RM.
    """
    entity = taxonomy.get(forced.exercise_id, {})
    pattern = entity.get("pattern")
    pattern = str(pattern) if pattern else None
    power = registry.is_power_pattern(pattern)
    if entity.get("bodyweight_type"):
        load_source = "bodyweight"
    elif entity.get("loadable"):
        load_source = "e1rm"
    else:
        load_source = "double_progression"
    role = "main" if forced.essential else "accessory"
    # A slot-shaped carrier for the shared candidate builder, which
    # reads sets/reps/RIR/essential for exposure and top-set facts.
    carrier = templates.Slot(
        id=forced.slot_id,
        sets=int(forced.sets),
        reps_low=int(forced.reps_low),
        reps_high=int(forced.reps_high),
        rir_low=None if power else forced.rir_target,
        rir_high=None if power else forced.rir_target,
        rest_s=forced.rest_s,
        essential=bool(forced.essential),
        load_source=load_source,
        default_exercise=forced.exercise_id, members=(forced.exercise_id,), role="power" if power else ("support" if forced.essential else "accessory"),
        power=power,
        quality_stop=registry.quality_stop_default if power else None,
    )
    return {
        "id": forced.slot_id,
        "role": role,
        "essential": bool(forced.essential),
        "scheme": {
            "sets": int(forced.sets),
            "reps_low": int(forced.reps_low),
            "reps_high": int(forced.reps_high),
            "rir_low": _optional_working_rir(carrier.rir_low, "forced scheme rir_low"),
            "rir_high": _optional_working_rir(
                carrier.rir_high, "forced scheme rir_high"
            ),
            "rest_seconds": forced.rest_s,
            "load_source": load_source,
            "power": power,
            "quality_stop": carrier.quality_stop,
        },
        "permitted_patterns": [pattern] if pattern else [],
        # Forced substitution keeps its amend shape: DUP, top-set and
        # main-candidate exposure never apply to it (issue #96, #98).
        "allow_top_set": False,
        "flare_override": None,
        "previous_choice": None,
        "candidates": [
            _candidate(
                forced.exercise_id,
                view=view,
                registry=registry,
                tax_config=tax_config,
                demand_catalogue=demand_catalogue,
                thresholds=thresholds,
                dwell_counts=dwell_counts,
                last_used=last_used,
                e1rm_basis=e1rm_basis,
                slot=carrier,
                stimulus_rating=stimulus_rating,
                spinal_costs=spinal_costs,
                spinal_excluded_patterns=spinal_excluded_patterns,
                load_adjustment=load_adjustment,
                decay_factor=decay_factor,
                load_evidence=load_evidence,
                rir_window=rir_window,
                forced_hold=True,
            )
        ],
    }





def _under_mev_facts(
    view: StoreView,
    context: RuleContext,
    *,
    for_date: str,
    injury: Any,
    taxonomy: Mapping[str, Any],
) -> dict[str, Any]:
    """Multi-week landmark facts for the under-MEV obligation (#96).

    Judged exactly as the Python reducer judged it: `volume.compute`
    over the configured window on sets prior to the session date
    (a same-date recorded session is what the plan replaces,
    DEC-VOLUME-32), declared-break reset weeks, landmark-group
    status. Groups with no observed sets in the window are not
    judged and carry no obligation, as in Python. Injury-blocked
    groups (DEC-INJURY-12) travel with their blocking region; the
    core records the block instead of adding volume.
    """
    from dataclasses import replace as _replace

    cfg = view.features.volume
    enabled = bool(cfg.under_mev_enabled and cfg.landmarks)
    document: dict[str, Any] = {
        "enabled": enabled,
        "add_sets": int(cfg.under_mev_add_sets),
        "allow_main_top_up": bool(cfg.top_up_allow_main),
        "groups": [],
    }
    if not enabled:
        return document
    breaks = view.declared_breaks()
    report = volume.compute(
        context.prior_to(for_date).sets,
        on_date=for_date,
        config=_replace(cfg, window_weeks=int(cfg.under_mev_weeks)),
        reset_weeks=(
            volume.reset_weeks(breaks, for_date, int(cfg.under_mev_weeks))
            if breaks
            else ()
        ),
        entities=taxonomy,
    )
    blocked = volume_budget.active_injury_volume_keys(injury, taxonomy)
    groups: dict[str, dict[str, Any]] = {}
    for row in report.get("patterns") or []:
        group = str(row.get("group") or volume.volume_target_key(str(row["pattern"])))
        if group in groups:
            continue
        groups[group] = {
            "group": group,
            "mev": float(row.get("mev") or 0.0),
            "average_sets": float(row.get("group_average") or 0.0),
            "weeks": int(cfg.under_mev_weeks),
            "status": str(row.get("status") or "untargeted"),
            "blocked_region": blocked.get(group),
        }
    document["groups"] = [groups[key] for key in sorted(groups)]
    return document


def _dose_ceiling(added_kg: float) -> dict[str, Any]:
    """Typed erector-dose ceiling from the thresholds YAML value.

    Zero is the YAML spelling of a bodyweight ceiling; positive
    is an added-load ceiling. Negative fails the export: config
    that cannot mean anything must not silently become
    bodyweight.
    """
    if added_kg < 0:
        raise ValueError(
            "thresholds modifiers.back_flare_erector_added_kg must not be negative"
        )
    if added_kg == 0:
        return {"kind": "bodyweight"}
    return {"kind": "added_kg", "kg": added_kg}



def _trim_facts(
    view: StoreView,
    context: RuleContext,
    *,
    for_date: str,
    profile: Mapping[str, Any],
    taxonomy: Mapping[str, Any],
    spinal_rule: Any,
) -> dict[str, Any]:
    """Exposure/MRV/spinal trim facts (schema v8, issue #96 PR B).

    History/config judgement stays adapter-side, arithmetic moves
    to the core: exposure opt-in + report, landmark MRVs + prior
    7-day working-set counts, PRG-SPINE-001 band factors + the
    prior week cost in the rule's own scaled units. Every YAML key
    relied on is required — a missing trim guardrail, landmark MRV
    or spinal param fails the export instead of defaulting.
    """
    exposure_cfg = exposure_feature.ExposureConfig.from_document(
        view.config.exposure_ratio
    )
    report = view.exposure_report()
    exposure = {
        "enabled": bool(profile.get("exposure_trim_enabled")),
        "signal": str(report.signal),
        "ratio": None if report.ratio is None else float(report.ratio),
        "abstain": [str(reason) for reason in report.abstain],
        "groups": [group.as_dict() for group in report.groups],
        "max_sets_per_session": int(exposure_cfg.trim_max_sets_per_session),
        "max_sets_per_item": int(exposure_cfg.trim_max_sets_per_item),
        "floor_sets": int(exposure_cfg.trim_floor_sets),
    }
    volume_cfg = volume.VolumeConfig.from_document(
        view.config.volume, view.config.volume_indirect
    )
    # Prior counts exactly as the Python cap judged them: working
    # sets in the 7 days before the session date (same-date work is
    # what the plan replaces), by volume-target key.
    prior = context.prior_to(for_date).sets
    prior_counts: dict[str, int] = {}
    if not prior.empty:
        start = (
            dt.date.fromisoformat(for_date) - dt.timedelta(days=7)
        ).isoformat()
        rows = prior[
            (prior["date"] > start)
            & (prior["date"] < for_date)
            & (prior["is_working_set"].astype(bool))
        ]
        for exercise_id in rows["exercise_id"]:
            pattern = taxonomy.get(str(exercise_id), {}).get("pattern")
            if pattern:
                key = volume.volume_target_key(str(pattern))
                prior_counts[key] = prior_counts.get(key, 0) + 1
    mrv = {
        "enabled": bool(volume_cfg.apply_mrv_cap),
        "groups": [
            {
                "group": str(group),
                "mrv": int(landmark[3]),
                "prior_sets": int(prior_counts.get(str(group), 0)),
            }
            for group, landmark in (volume_cfg.landmarks or {}).items()
        ],
    }
    rules_registry.spinal_params(spinal_rule)  # fail-fast YAML check
    week = rules_registry.iso_week(for_date)
    prior_week = rules_registry.weekly_spinal_costs(
        spinal_rule, context.prior_to(for_date)
    ).get(week, {})
    spinal = {
        "week": week,
        "cap": float(view.features.spinal_cap),
        "prior_cost": float(prior_week.get("cost", 0.0)),
        # Prior exposure composition (schema v9): the minimum
        # gate's spinal-cap issue names the whole week.
        "prior_mix": [
            {"exercise_id": str(exercise_id), "exposures": int(count)}
            for exercise_id, count in sorted(
                (prior_week.get("exercises") or {}).items()
            )
        ],
        "set_factors": [dict(band) for band in view.features.spinal_set_factors],
        "intensity_factors": [
            dict(band) for band in view.features.spinal_intensity_factors
        ],
    }
    return {"exposure": exposure, "mrv": mrv, "spinal": spinal}



def _round_down(value: float, increment: float) -> float:
    """Round down to the equipment increment (core arithmetic)."""
    if increment <= 0:
        return float(value)
    return math.floor((float(value) + 1e-9) / increment) * increment


def _load_evidence(
    view: StoreView,
    conn: sqlite3.Connection,
    taxonomy: Mapping[str, Any],
    exercise_ids: list[str],
    for_date: str,
) -> dict[str, dict[str, Any]]:
    """Load evidence per candidate (schema v15, issue #105).

    One grouped pass over the full clean-set history (the
    exporter's bounded frame would miss a load older than the
    e1RM window): clean, non-voided, non-superseded sets, history
    equivalents included, at or before the session date. Per
    candidate: the latest working load with its set provenance,
    and the PRG-DP-001 hold/add-increment decision judged exactly
    as the rule judges it — scoped exercises only, last
    `window_sessions` sessions containing the lift, comparable
    sets working with RIR present and no REPS_TYPO flag, add only
    when every comparable set reached the rep-range top at or
    above `min_rir_at_top`. Rule params are YAML-owned and
    fail-fast: a missing key fails the export, never defaults.
    """
    document = rules_loader.load_document_text(view.config.rule_document)
    rule = document.rule("PRG-DP-001")
    params = rule.params
    if "min_rir_at_top" not in params or "window_sessions" not in rule.check_args:
        raise ValueError(
            "PRG-DP-001 requires min_rir_at_top and window_sessions; "
            "missing rule params fail the export, never default"
        )
    min_rir = int(params["min_rir_at_top"])
    window_sessions = int(rule.check_args["window_sessions"])
    if window_sessions <= 0:
        raise ValueError("PRG-DP-001 window_sessions must be positive")
    scoped = set(document.scope_exercises(rule.scope) or ())
    rep_ranges = templates.all_rep_ranges(
        body=view.config.session_types,
        collections_document=view.config.collections,
        entities=taxonomy,
        patterns_document=view.config.patterns,
    )

    equivalents_of: dict[str, list[str]] = {}
    for candidate, props in taxonomy.items():
        target = props.get("history_equivalent_of")
        if isinstance(target, str):
            equivalents_of.setdefault(target, []).append(candidate)
    wanted: dict[str, tuple[str, ...]] = {
        exercise_id: (exercise_id, *equivalents_of.get(exercise_id, ()))
        for exercise_id in exercise_ids
    }
    query_ids = sorted({eid for ids in wanted.values() for eid in ids})
    # exercise -> rows (date, set_id, session_id, load, reps, rir,
    # flags, is_working), sorted by (date, set_id).
    rows_by_exercise: dict[str, list[tuple[Any, ...]]] = {}
    if query_ids:
        placeholders = ", ".join("?" for _ in query_ids)
        rows = conn.execute(
            "SELECT s.exercise_id, s.occurred_on, s.set_id, s.session_id,"
            " s.load_kg, s.reps, s.rir, s.flags, s.is_working_set"
            " FROM clean_set s JOIN raw_row r ON r.raw_id = s.raw_id"
            " JOIN session sess ON sess.session_id = s.session_id"
            " WHERE s.voided = 0 AND sess.voided = 0"
            " AND NOT EXISTS (SELECT 1 FROM clean_set child"
            " WHERE child.supersedes_id = s.set_id)"
            f" AND s.occurred_on <= ? AND s.exercise_id IN ({placeholders})"
            " ORDER BY s.occurred_on, s.set_id",
            (for_date, *query_ids),
        )
        for row in rows:
            rows_by_exercise.setdefault(str(row[0]), []).append(tuple(row[1:]))

    evidence: dict[str, dict[str, Any]] = {}
    for exercise_id, equivalents in wanted.items():
        history = sorted(
            (
                row
                for eid in equivalents
                for row in rows_by_exercise.get(eid, [])
            ),
            key=lambda row: (str(row[0]), int(row[1])),
        )
        latest: tuple[str, int, float] | None = None
        for occurred_on, set_id, _session, load_kg, *_rest in history:
            if load_kg is None:
                continue
            stamp = (str(occurred_on), int(set_id), float(load_kg))
            # Working sets only carry a load forward.
            if _rest[-1] and (latest is None or stamp[:2] > latest[:2]):
                latest = stamp
        decision = "hold_load"
        rep_range = rep_ranges.get(exercise_id)
        if exercise_id in scoped and rep_range is not None and history:
            session_order = list(dict.fromkeys(str(row[2]) for row in history))
            recent = set(session_order[-window_sessions:])
            comparable = [
                row
                for row in history
                if str(row[2]) in recent
                and row[7]
                and row[4] is not None
                and row[5] is not None
                and "REPS_TYPO" not in str(row[6] or "")
            ]
            if comparable and all(
                int(row[4]) >= int(rep_range[1]) and float(row[5]) >= min_rir
                for row in comparable
            ):
                decision = "add_increment"
        evidence[exercise_id] = {
            "prior_load_kg": latest[2] if latest is not None else None,
            "evidence_ref": (
                f"set:{latest[0]}/{latest[1]}" if latest is not None else None
            ),
            "decision": decision,
        }
    return evidence


def _load_fact(
    *,
    slot: Any,
    entity: Mapping[str, Any],
    e1rm_basis: Mapping[str, Any] | None,
    evidence: Mapping[str, Any],
    increment_kg: float,
    forced_hold: bool,
) -> dict[str, Any]:
    """Typed load fact for one candidate in one slot (schema v15).

    The adapter judges which shape the history supports and
    stamps the evidence; the core validates the fact, recomputes
    the base load from the evidence and applies every modifier.
    An amendment's forced pick holds its prior load (the amend
    shape never progresses a substitution the athlete just chose).
    """
    prior = evidence.get("prior_load_kg")
    prior = None if prior is None else float(prior)
    evidence_ref = evidence.get("evidence_ref") if prior is not None else None
    bodyweight = bool(entity.get("bodyweight_type"))
    loadable = bool(entity.get("loadable"))
    time_based = bool(entity.get("time_based"))
    load_source = str(slot.load_source)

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
            "evidence_ref": evidence_ref if with_prior else None,
            "unknown_reason": unknown_reason,
        }

    if bool(slot.power):
        if bodyweight:
            return fact("power_quality", 0.0)
        return fact(
            "power_quality",
            None,
            unknown_reason="power_quality_stop_no_load_target",
        )
    if time_based:
        if bodyweight:
            return fact("time_based", 0.0)
        if prior is not None:
            return fact("time_based", _round_down(prior, increment_kg))
        return fact("time_based", None, unknown_reason="no_working_history")
    if load_source == "bodyweight":
        if bodyweight:
            return fact("bodyweight", 0.0)
        return fact(
            "unknown",
            None,
            unknown_reason="bodyweight_source_mismatch",
            with_prior=False,
        )
    if load_source == "e1rm":
        if loadable and e1rm_basis is not None:
            return fact("e1rm", None, with_prior=False)
        if not loadable:
            if bodyweight:
                # Bodyweight work has no external load to solve from a
                # basis; keep it a zero-added-load bodyweight fact even
                # when the slot's default load source is e1rm.
                return fact("bodyweight", 0.0)
            if prior is not None:
                return fact("not_loadable", _round_down(prior, increment_kg))
            return fact("not_loadable", None, unknown_reason="no_working_history")
        if prior is not None:
            return fact("latest_load", _round_down(prior, increment_kg))
        return fact(
            "unknown", None, unknown_reason="no_e1rm_basis", with_prior=False
        )
    # Double progression.
    if not loadable and not bodyweight:
        if prior is not None:
            return fact("not_loadable", _round_down(prior, increment_kg))
        return fact("not_loadable", None, unknown_reason="no_working_history")
    decision = "hold_load" if forced_hold else str(evidence.get("decision") or "hold_load")
    if prior is None:
        if bodyweight:
            return fact("double_progression", 0.0, decision=decision)
        return fact(
            "double_progression",
            None,
            decision=decision,
            unknown_reason="no_working_history",
        )
    if bodyweight and prior == 0.0:
        return fact("double_progression", 0.0, decision=decision)
    raw = prior + increment_kg if decision == "add_increment" else prior
    return fact(
        "double_progression", _round_down(raw, increment_kg), decision=decision
    )


def _rir_windows(
    view: StoreView, exercise_ids: list[str]
) -> dict[str, Mapping[str, Any] | None]:
    """PRG-RIR-001 window per candidate, from the rule document.

    Per-exercise override or the rule default, exactly as the
    Python validator resolves it; no window in the rule means
    `None`, never an invented band.
    """
    document = rules_loader.load_document_text(view.config.rule_document)
    params = document.rule("PRG-RIR-001").params
    per_exercise = params.get("per_exercise_rir") or {}
    default = params.get("default_rir")
    return {
        exercise_id: per_exercise.get(exercise_id, default)
        for exercise_id in exercise_ids
    }


def _session_fit_facts(
    view: StoreView,
    *,
    settings: Any,
    thresholds: Thresholds,
    required_minutes: int,
) -> dict[str, Any]:
    """Technique/minimum/time-fit facts (schema v9, issue #96 PR C).

    YAML constants are parsed through the same fail-fast config
    classes the flag-off reducers use, always — requested or
    not — so a missing technique/minimum key fails the export
    instead of hiding behind an unrequested stage. Request state
    is stamped by the prescriber; the exporter alone emits the
    unrequested shape. The time target is the profile's required
    maximum (no fallback exists).
    """
    technique_cfg = technique_throttle_mod.TechniqueThrottleConfig.from_document(
        view.config.technique_throttle
    )
    minimum_cfg = minimum_session_mod.MinimumSessionConfig.from_document(
        view.config.minimum_session
    )
    return {
        "technique": {
            "requested": False,
            "include_main": True,
            "patterns": None,
            "pattern_note": None,
            "load_multiplier": float(technique_cfg.load_multiplier),
            "rir_floor": _working_rir(technique_cfg.rir_floor, "technique rir_floor"),
            "rir_cap": _working_rir(technique_cfg.rir_cap, "technique rir_cap"),
        },
        "minimum": {
            "requested": False,
            "target_minutes": None,
            "include_main": False,
        },
        "time_fit": {
            "enabled": True,
            "target_minutes": int(required_minutes),
        },
        # Accessory-only rescue (schema v15): generation rescues
        # an empty main pool; the prescriber disables it on the
        # pruned forced document, whose chosen slot must resolve
        # or refuse explicitly.
        "accessory_fallback_enabled": True,
        "config": {
            "targets_minutes": [int(v) for v in minimum_cfg.targets_minutes],
            "default_target_minutes": int(minimum_cfg.default_target_minutes),
            "accessory_floor_sets": int(minimum_cfg.accessory_floor_sets),
            "main_lift_floor_sets": int(minimum_cfg.main_lift_floor_sets),
            "set_seconds": int(minimum_cfg.set_seconds),
            "warmup_set_seconds": int(minimum_cfg.warmup_set_seconds),
            "pattern_history_days": int(minimum_cfg.pattern_history_days),
            "accessory_max_sets": int(minimum_cfg.accessory_max_sets),
        },
        "protect_top_set": bool(settings.top_set_protect_top_set),
        "e1rm_window_days": int(thresholds.e1rm_window_days),
    }



def _safety_document(
    conn: sqlite3.Connection,
    *,
    for_date: str,
    injury_config: Any,
    registry: Any,
    thresholds: Thresholds,
    candidates: list[str],
    taxonomy: Mapping[str, Any],
) -> dict[str, Any]:
    """Raw safety rows + resolved safety policy (schema v19, #98 PR 2).

    The adapter extracts bounded raw records and the core derives
    injury/flare/back-flare state, suitability, vetoes, pattern
    disablement, injury exclusion/regions, the per-lift injury
    ceiling and the back-flare treatment. Bounds:

    * symptom rows in the entry-age window (the widest configured
      `max_entry_age_days`) ending on the session date, plus the
      latest dated and latest known-as-of carry-in row per region
      before the window — flare state persists until a level-0 row
      and has no age bound, so the carry-ins are what keep an old
      flare visible without shipping the whole log;
    * the latest suitability rating per pool candidate on or
      before the date (bounded by pool size);
    * constraint records that can match a pool candidate by
      exercise or pattern, plus their supersession-chain closure
      (predecessors and successors), with no date pre-filter: the
      core judges declared dates and tombstones;
    * every configured injury region/link clause and pattern
      registry entry (bounded by YAML/taxonomy size).

    Missing resolved policy fails the export, never defaults.
    The document stays in memory; snapshots store its hash and
    diagnostics, not these rows.
    """
    if (
        injury_config.ceiling_direct is None
        or injury_config.ceiling_indirect is None
        or injury_config.flare_mild_max_level is None
        or injury_config.flare_full_min_level is None
        or injury_config.back_flare_region is None
        or not injury_config.regions
    ):
        raise ValueError(
            "injuries config missing required safety policy: load_ceiling, "
            "flare_severity and exactly one policy.back_flare region"
        )
    regions = list(injury_config.regions.values())
    region_names = [rule.region for rule in regions]
    window_days = max(rule.max_entry_age_days for rule in regions)
    window_start = (
        dt.date.fromisoformat(for_date) - dt.timedelta(days=window_days)
    ).isoformat()
    placeholders = ", ".join("?" for _ in region_names)
    symptom_by_id: dict[int, dict[str, Any]] = {}

    def add_symptom(row: Any) -> None:
        symptom_by_id[int(row["log_id"])] = {
            "log_id": int(row["log_id"]),
            "region": str(row["region"]).lower(),
            "logged_on": str(row["logged_on"])[:10],
            "recorded_on": str(row["created_at"])[:10],
            "timing": str(row["timing"]),
            "level": int(row["level"]),
        }

    for row in conn.execute(
        f"SELECT log_id, region, logged_on, created_at, timing, level "
        f"FROM symptom_log WHERE lower(region) IN ({placeholders}) "
        f"AND logged_on >= ? AND logged_on <= ? ORDER BY log_id",
        (*region_names, window_start, for_date),
    ):
        add_symptom(row)
    for region in region_names:
        # Carry-ins: latest dated row and latest known-as-of row
        # on or before the date, wherever they fall.
        for known_as_of in (False, True):
            clause = "AND substr(created_at, 1, 10) <= ?" if known_as_of else ""
            params: tuple[Any, ...] = (
                (region, for_date, for_date) if known_as_of else (region, for_date)
            )
            row = conn.execute(
                f"SELECT log_id, region, logged_on, created_at, timing, level "
                f"FROM symptom_log WHERE lower(region) = ? AND logged_on <= ? "
                f"{clause} ORDER BY logged_on DESC, log_id DESC LIMIT 1",
                params,
            ).fetchone()
            if row is not None:
                add_symptom(row)

    suitability_rows = []
    if candidates:
        placeholders = ", ".join("?" for _ in candidates)
        for row in conn.execute(
            f"SELECT s.exercise_id, s.rated_on, s.can_do, s.will_do, s.feels_bad "
            f"FROM exercise_suitability s JOIN ("
            f"  SELECT exercise_id, MAX(rated_on) AS latest "
            f"  FROM exercise_suitability WHERE rated_on <= ? "
            f"  AND exercise_id IN ({placeholders}) GROUP BY exercise_id"
            f") l ON l.exercise_id = s.exercise_id AND l.latest = s.rated_on "
            f"ORDER BY s.exercise_id",
            (for_date, *candidates),
        ):
            suitability_rows.append({
                "exercise_id": str(row["exercise_id"]),
                "rated_on": str(row["rated_on"])[:10],
                "can_do": None if row["can_do"] is None else bool(row["can_do"]),
                "will_do": None if row["will_do"] is None else bool(row["will_do"]),
                "feels_bad": (
                    None if row["feels_bad"] is None else bool(row["feels_bad"])
                ),
            })

    candidate_patterns = {
        str(taxonomy.get(exercise_id, {}).get("pattern"))
        for exercise_id in candidates
        if taxonomy.get(exercise_id, {}).get("pattern")
    }
    constraint_by_id: dict[int, dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT constraint_id, supersedes_constraint_id, retired, kind, region, "
        "severity, forbidden_exercises, forbidden_patterns, since, settled_on, "
        "created_at FROM athlete_constraint ORDER BY constraint_id"
    ):
        constraint_by_id[int(row["constraint_id"])] = {
            "constraint_id": int(row["constraint_id"]),
            "supersedes_constraint_id": (
                None
                if row["supersedes_constraint_id"] is None
                else int(row["supersedes_constraint_id"])
            ),
            "retired": bool(row["retired"]),
            "kind": str(row["kind"]),
            "region": str(row["region"]),
            "severity": str(row["severity"]),
            "forbidden_exercises": [
                str(item) for item in json.loads(row["forbidden_exercises"] or "[]")
            ],
            "forbidden_patterns": [
                str(item) for item in json.loads(row["forbidden_patterns"] or "[]")
            ],
            "since": str(row["since"])[:10] if row["since"] else None,
            "settled_on": (
                str(row["settled_on"])[:10] if row["settled_on"] else None
            ),
            "recorded_on": str(row["created_at"])[:10],
        }
    successor_of = {
        row["supersedes_constraint_id"]: row["constraint_id"]
        for row in constraint_by_id.values()
        if row["supersedes_constraint_id"] is not None
    }
    keep: set[int] = set()
    for row in constraint_by_id.values():
        if set(row["forbidden_exercises"]) & set(candidates) or (
            set(row["forbidden_patterns"]) & candidate_patterns
        ):
            keep.add(row["constraint_id"])
    # Supersession-chain closure in both directions.
    frontier = list(keep)
    while frontier:
        current = frontier.pop()
        row = constraint_by_id[current]
        for neighbour in (row["supersedes_constraint_id"], successor_of.get(current)):
            if neighbour is not None and neighbour in constraint_by_id \
                    and neighbour not in keep:
                keep.add(neighbour)
                frontier.append(neighbour)

    def link(clause: Any) -> dict[str, Any]:
        return {
            "patterns": list(clause.patterns),
            "muscles": list(clause.muscles),
            "flags": list(clause.flags),
            "exercises": list(clause.exercises),
        }

    return {
        "symptom_rows": [symptom_by_id[key] for key in sorted(symptom_by_id)],
        "suitability_rows": suitability_rows,
        "constraint_rows": [
            constraint_by_id[key] for key in sorted(keep)
        ],
        "injury_regions": [
            {
                "region": rule.region,
                "signal_enabled": bool(rule.signal_enabled),
                "max_entry_age_days": int(rule.max_entry_age_days),
                "direct": link(rule.direct),
                "indirect": link(rule.indirect),
                "irritants": link(rule.irritants),
            }
            for rule in regions
        ],
        "load_ceiling": {
            "direct": float(injury_config.ceiling_direct),
            "indirect": float(injury_config.ceiling_indirect),
            "excluded_regions": list(injury_config.ceiling_excluded_regions),
        },
        "flare_policy": {
            "back_region": injury_config.back_flare_region,
            "mild_max_level": int(injury_config.flare_mild_max_level),
            "full_min_level": int(injury_config.flare_full_min_level),
            "erector_sets": int(thresholds.back_flare_erector_sets),
            "erector_dose": _dose_ceiling(
                float(thresholds.back_flare_erector_added_kg)
            ),
        },
        "suitability_defaults": dict(SUITABILITY_DEFAULTS),
        "patterns": {
            pattern: {"enabled": bool(entry.enabled), "power": bool(entry.power)}
            for pattern, entry in sorted(registry.entries.items())
        },
    }


def build_document(
    conn: sqlite3.Connection,
    *,
    for_date: str,
    session_type: str,
    seed: int | None = None,
    node_budget: int | None = None,
    store: StoreView | None = None,
    forced_slot: ForcedSlot | None = None,
) -> dict[str, Any]:
    """Resolve one input document from an open connection.

    Read-only: nothing is written. `store` is the caller's already-resolved
    view (the flagged prescriber's build shares its one configuration read);
    without it a view is resolved from the connection for `for_date`.

    With `forced_slot` (issue #88 part B, amendment substitution/addition)
    the document additionally carries one appended slot whose only
    candidate is the athlete-chosen exercise, resolved through exactly
    the same candidate-fact machinery as every template pool (vetoes,
    injury exclusion, suitability, e1RM basis, stimulus, injury
    regions) — the chosen exercise is included in `all_candidates` even
    when no template pool contains it, so none of its facts are stubs.
    The caller prunes the document to that slot before running the CLI;
    generation exports pass no forced slot and are unchanged.
    """
    if session_type not in templates.SESSION_TYPES:
        raise ValueError(
            f"unknown session type {session_type!r}; expected one of {templates.SESSION_TYPES}"
        )
    view = store if store is not None else StoreView.from_connection(conn, for_date)
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    template = templates.SessionTemplate.from_document(
        session_type, view.config.session_types,
        collections_document=view.config.collections,
        entities=taxonomy,
        patterns_document=view.config.patterns,
    )
    policy = generator._policy_for_store(view)
    registry = generator._registry_for(view, taxonomy)
    main_slot = generator._main_slot(template, taxonomy)
    settings = view.resolver_settings
    # Profile-resolved thresholds, not the raw YAML document: the
    # feature resolution already parsed config.thresholds fail-fast
    # and applied registry overrides (e1RM window/source and the
    # load_adjustment block), exactly as the flag-off engine reads
    # resolved.thresholds. Reading the document here would silently
    # drop those overrides flag-on.
    thresholds = view.features.thresholds
    tax_config = selection_tax.TaxConfig.from_document(view.config.selection_tax)
    demand_catalogue = demands_feature.DemandCatalogue.from_document(view.demands)

    raw_pools = {
        slot.id: generator._candidate_ids(slot)
        for slot in template.slots
    }
    all_candidates = sorted(
        {eid for pool in raw_pools.values() for eid in pool}
        | ({forced_slot.exercise_id} if forced_slot is not None else set())
    )
    # Known-as-of injury signal, still adapter-judged only for the
    # under-MEV blocked-region fact (issue #98 PR 4 moves volume
    # history); every safety fact itself is core-derived from the
    # raw rows in the document's safety block (schema v19, PR 2).
    injury = view.injury_signal(
        ramp_week=view.dated_state().block_week_index,
        known_as_of=True,
    )
    dwell_counts = _dwell_counts_as_of(
        conn, before_date=for_date, target=settings.dwell_target
    )
    last_used = view.last_used(before_date=for_date)
    previous = view.previous_choices(
        session_type=session_type,
        before_date=for_date,
        slot_ids=tuple(slot.id for slot in template.slots),
    )

    # Bound the history frame to what the exporter reads from it: the
    # load-base selector discards sets older than the e1RM window, and
    # spinal spent needs only the current week. Enrichment is per-row
    # (`features.derived.enrich`), and the dated state (gap days) is
    # derived from its own queries, not this frame, so no exported
    # value can change. Loading/enriching the whole history was the
    # single largest remaining cost after the derived-inputs gather.
    week_start, _week_end = generator._week_bounds(for_date)
    window_start = (
        dt.date.fromisoformat(for_date)
        - dt.timedelta(days=max(int(thresholds.e1rm_window_days), 0))
    ).isoformat()
    # Under-MEV facts judge a multi-week window (issue #96); widen
    # the frame to cover it when the configured window reaches past
    # the e1RM window, so no landmark average is judged on a
    # truncated frame.
    volume_cfg = view.features.volume
    # MRV trim facts judge the prior 7 days (issue #96 PR B).
    window_start = min(
        window_start,
        (dt.date.fromisoformat(for_date) - dt.timedelta(days=7)).isoformat(),
    )
    if volume_cfg.under_mev_enabled and volume_cfg.landmarks:
        monday = dt.date.fromisoformat(week_start)
        under_start = (
            monday - dt.timedelta(weeks=max(1, int(volume_cfg.under_mev_weeks)) - 1)
        ).isoformat()
        window_start = min(window_start, under_start)
    context = RuleContext.from_view(
        view,
        start=min(week_start, window_start),
        end=for_date,
        rep_ranges=templates.all_rep_ranges(
            body=view.config.session_types,
            collections_document=view.config.collections,
            entities=taxonomy,
            patterns_document=view.config.patterns,
        ),
        spinal_cap=view.features.spinal_cap,
        spinal_costs=view.features.spinal_costs,
        entities=taxonomy,
        decay=e1rm_decay.DecayConfig.from_document(view.config.decay),
    )
    e1rm_bases, decay_factors = _e1rm_bases(
        view, context, thresholds, all_candidates, for_date
    )
    load_evidence = _load_evidence(view, conn, taxonomy, all_candidates, for_date)
    rir_windows = _rir_windows(view, all_candidates)
    # Load-reduction facts (schema v7, issue #96 PR A): injury
    # ceiling per candidate from the resolved signal + YAML link
    # table (low back excluded inside load_guard, MOD-BACK-001 owns
    # it), and per-lift component scores from the bounded history
    # frame with the profile VBT calibration — the same calibration
    # the flag-off injury stage builds. One grouped pass for every
    # pool candidate; the core derives adjustment/trigger/factor.
    # Link table from the bundle; profile-resolved ceiling values and
    # structural injury policy (flare boundary, back-flare region)
    # reach the Rust core. Flag-off deliberately keeps the YAML
    # boundary and low_back semantics (issue #98 PR 2).
    injury_config = view.features.injury_config(
        injury_signal.InjuryConfig.from_document(
            view.config.injuries, taxonomy=view.taxonomy
        )
        if view.config.injuries
        else injury_signal.InjuryConfig.load(),
        include_structural_overrides=True,
    )
    vbt_cal = vbt_calibration.calibrate_recent(
        context.sets,
        for_date,
        window_days=view.features.vbt.window_days,
        params=view.features.vbt.calibration_params(),
        entities=taxonomy,
    )
    lift_facts = lift_adjustment.components_for(
        context.sets,
        all_candidates,
        for_date,
        calibration=vbt_cal,
        entities=taxonomy,
        config=thresholds.load_adjustment,
    )
    load_adjustment_facts = {
        exercise_id: {
            "lift_components": {
                str(name): float(value)
                for name, value in lift_facts[exercise_id].components.items()
            },
            "lift_n_sets": int(lift_facts[exercise_id].n_sets),
            "lift_last_date": lift_facts[exercise_id].last_date,
        }
        for exercise_id in all_candidates
    }
    role_quality_config = role_quality.RoleQualityConfig.from_document(
        view.config.role_quality
    )
    stimulus_ratings = {
        exercise_id: role_quality.stimulus_rating(
            exercise_id,
            entities=taxonomy,
            demands=demand_catalogue,
            config=role_quality_config,
        )
        for exercise_id in all_candidates
    }
    spinal_rule = generator._spinal_rule()
    # YAML authoritative, fail-fast (issue #96 PR B): a missing
    # PRG-SPINE-001 param fails the export, never defaults.
    spinal_params = rules_registry.spinal_params(spinal_rule)
    spinal_costs = {
        **{str(k): float(v) for k, v in spinal_params["costs"].items()},
        **{str(k): float(v) for k, v in view.features.spinal_costs.items()},
    }
    spinal_excluded_patterns = frozenset(spinal_params["excluded_patterns"])

    profile = view.athlete_profile(as_of=for_date) or {}
    undulation_config = _undulation_config(view)
    calendar = _calendar_facts(
        view, for_date=for_date, profile=profile, thresholds=thresholds
    )
    under_mev_doc = _under_mev_facts(
        view, context, for_date=for_date, injury=injury, taxonomy=taxonomy
    )

    slots = []
    for position, slot in enumerate(template.slots):
        role = generator._slot_role(slot, main_slot)
        slots.append(
            {
                "id": slot.id,
                "role": role,
                "essential": bool(slot.essential),
                "scheme": {
                    "sets": int(slot.sets),
                    "reps_low": int(slot.reps_low),
                    "reps_high": int(slot.reps_high),
                    "rir_low": _optional_working_rir(
                        slot.rir_low, f"slot {slot.id} scheme rir_low"
                    ),
                    "rir_high": _optional_working_rir(
                        slot.rir_high, f"slot {slot.id} scheme rir_high"
                    ),
                    "rest_seconds": slot.rest_s,
                    "load_source": str(slot.load_source),
                    "power": bool(slot.power),
                    "quality_stop": (
                        slot.quality_stop
                        or (registry.quality_stop_default if slot.power else None)
                    ),
                },
                "permitted_patterns": sorted(
                    generator._permitted_patterns(
                        slot, role, policy, main_slot, taxonomy
                    )
                ),
                "allow_top_set": True,
                # Raw template flare override (schema v19); the
                # core resolves the per-candidate treatment.
                "flare_override": (
                    slot.flare if slot.flare in ("hold_effort", "erector_dose")
                    else None
                ),
                "previous_choice": _previous_choice(
                    previous.get(position), taxonomy=taxonomy, registry=registry
                ),
                "candidates": [
                    _candidate(
                        exercise_id,
                        view=view,
                        registry=registry,
                        tax_config=tax_config,
                        demand_catalogue=demand_catalogue,
                        thresholds=thresholds,
                        dwell_counts=dwell_counts,
                        last_used=last_used,
                        e1rm_basis=e1rm_bases.get(exercise_id),
                        slot=slot,
                        stimulus_rating=stimulus_ratings.get(exercise_id),
                        spinal_costs=spinal_costs,
                        spinal_excluded_patterns=spinal_excluded_patterns,
                        load_adjustment=load_adjustment_facts[exercise_id],
                        decay_factor=decay_factors.get(exercise_id, 1.0),
                        load_evidence=load_evidence[exercise_id],
                        rir_window=rir_windows.get(exercise_id),
                    )
                    for exercise_id in raw_pools[slot.id]
                ],
            }
        )

    if forced_slot is not None:
        slots.append(
            _forced_slot_document(
                forced_slot,
                view=view,
                taxonomy=taxonomy,
                registry=registry,
                tax_config=tax_config,
                demand_catalogue=demand_catalogue,
                thresholds=thresholds,
                dwell_counts=dwell_counts,
                last_used=last_used,
                e1rm_basis=e1rm_bases.get(forced_slot.exercise_id),
                stimulus_rating=stimulus_ratings.get(forced_slot.exercise_id),
                spinal_costs=spinal_costs,
                spinal_excluded_patterns=spinal_excluded_patterns,
                load_adjustment=load_adjustment_facts[forced_slot.exercise_id],
                decay_factor=decay_factors.get(forced_slot.exercise_id, 1.0),
                load_evidence=load_evidence[forced_slot.exercise_id],
                rir_window=rir_windows.get(forced_slot.exercise_id),
            )
        )

    # Scaled spent (issue #105): this week's cost from the rule's
    # own scaled function over performed work before the session.
    week = rules_registry.iso_week(for_date)
    spinal_spent = float(
        rules_registry.weekly_spinal_costs(
            spinal_rule, context.prior_to(for_date)
        ).get(week, {}).get("cost", 0.0)
    )
    panel = volume_budget.week_panel_from_store(
        view, for_date, [], session_type=session_type
    )
    required_minutes = int(view.required_target())
    session_fit = _session_fit_facts(
        view,
        settings=settings,
        thresholds=thresholds,
        required_minutes=required_minutes,
    )
    injury_preference_doc = view.config.injury_preference or {}
    injury_enabled = bool(settings.injury_preference_enabled)
    warmup = view.features.warmup

    return {
        "schema_version": SCHEMA_VERSION,
        "session": {
            "date": for_date,
            "session_type": session_type,
            # YAML-authoritative session-type hinge flags (schema v18,
            # issue #98 PR 1); the core derives session.hinge_day.
            "hinge_day_by_type": templates.hinge_day_by_session_type(
                view.config.session_types
            ),
        },
        "calendar": calendar,
        "slots": slots,
        "choose_one_groups": [
            {"id": group, "slot_ids": list(alternatives)}
            for group, alternatives in template.choose_one
        ],
        "constraints": {
            "required_patterns": list(
                generator._required_pattern_keys(policy, session_type, registry)
            ),
            "spinal": {
                "cap": float(view.features.spinal_cap),
                "spent": float(spinal_spent),
                "set_factors": [dict(b) for b in view.features.spinal_set_factors],
                "intensity_factors": [
                    dict(b) for b in view.features.spinal_intensity_factors
                ],
            },
            "volume": {
                "groups": [
                    {
                        "group": group,
                        "target_sets": float(row["target"]),
                        "done_sets": float(row["completed"]),
                    }
                    for group, row in panel["groups"].items()
                ],
                "band_low_total_sets": float(panel["band"]["low"]),
                "band_high_total_sets": float(panel["band"]["high"]),
                "tolerance": float(view.budget.tolerance),
                "band_min_sets": float(view.budget.band_min),
            },
            "time_target_minutes": required_minutes,
            "top_set": {
                "intent": str(settings.top_set_mode),
                "backoff_percent": float(settings.top_set_backoff_percent),
                "fallback_above_rir": _working_rir(
                    settings.top_set_fallback_above_rir, "top_set fallback_above_rir"
                ),
                # DEC-RESOLVER-14 policy from YAML, required: the
                # core compiles in no absorbed-bump limit.
                "max_absorbed_rir_bump": int(settings.top_set_max_absorbed_rir_bump),
                # Top-set RIR per configured scheme; the core resolves the
                # competition window and the final-scheme RIR (schema v18,
                # issue #98 PR 1).
                "rir_by_scheme": {
                    "maximal": _working_rir(
                        settings.top_set_rir_maximal, "top_set rir maximal"
                    ),
                    "strength": _working_rir(
                        settings.top_set_rir_strength, "top_set rir strength"
                    ),
                },
                "default_rir": _working_rir(
                    settings.top_set_rir_off, "top_set default rir"
                ),
            },
        },
        "modifiers": {
            # The flare reading is core-derived from the raw
            # symptom rows (schema v19); only the calibration
            # fact remains adapter-judged here (issue #98 PR 3).
            "continuity_calibration": _continuity_calibration_fact(
                conn, view, thresholds, taxonomy, for_date
            ),
        },
        "undulation": undulation_config,
        "under_mev": under_mev_doc,
        "safety": _safety_document(
            conn,
            for_date=for_date,
            injury_config=injury_config,
            registry=registry,
            thresholds=thresholds,
            candidates=all_candidates,
            taxonomy=taxonomy,
        ),
        "session_fit": session_fit,
        "trims": _trim_facts(
            view,
            context,
            for_date=for_date,
            profile=profile,
            taxonomy=taxonomy,
            spinal_rule=spinal_rule,
        ),
        "deload": {
            # Decision facts are request state the adapter stamps
            # (rust_prescriber.export_document); the exporter alone
            # resolves no deload state. Config is the profile-
            # resolved YAML prescription arithmetic, always present
            # so the document states the configuration honestly.
            "applied": None,
            "suggestion": None,
            "config": {
                "set_reduction": int(view.features.deload.set_reduction),
                "minimum_sets": int(view.features.deload.minimum_sets),
                "include_essential": bool(view.features.deload.include_essential),
                "load_multiplier": float(view.features.deload.load_multiplier),
                "rir_add": int(view.features.deload.rir_add),
                "primary_rir_cap": _working_rir(
                    view.features.deload.primary_rir_cap, "deload primary_rir_cap"
                ),
            },
        },
        "settings": {
            "dwell": {
                "target": int(settings.dwell_target),
                "tau": float(settings.dwell_tau),
                "probability": float(settings.dwell_probability),
                "exploration_floor": float(settings.dwell_exploration_floor),
                # Optional: reproducibility is not required; a seed only
                # pins the dwell draw when the caller wants it pinned.
                "seed": seed,
            },
            # Profile setting, whose committed default is YAML
            # (settings-defaults.v1.yaml); no compiled fallback here.
            "node_budget": int(
                node_budget
                if node_budget is not None
                else settings.rust_node_budget
            ),
            "role_quality": _role_quality_settings(role_quality_config),
            "eligibility": {
                "require_can_do": bool(settings.require_can_do),
                "unrated_mode": str(settings.unrated_mode),
                "will_do_blocks": bool(settings.will_do_blocks),
                "feels_bad_blocks": bool(settings.feels_bad_blocks),
            },
            "injury_preference": {
                "enabled": injury_enabled,
                "level_values": (
                    {
                        str(k): float(v)
                        for k, v in (injury_preference_doc.get("levels") or {}).items()
                    }
                    if injury_enabled
                    else {}
                ),
                "region_weights": (
                    {
                        str(region): {
                            str(dimension): float(weight)
                            for dimension, weight in (weights or {}).items()
                        }
                        for region, weights in (
                            injury_preference_doc.get("regions") or {}
                        ).items()
                    }
                    if injury_enabled
                    else {}
                ),
            },
            "warmup": {
                "enabled": bool(warmup.enabled),
                "percents": [float(p) for p in warmup.percents],
                "reps": [int(r) for r in warmup.reps],
                "bar_kg": float(warmup.bar_kg),
                "bar_reps": int(warmup.bar_reps),
                "apply_to_essential": bool(warmup.apply_to_essential),
            },
            "competition": {
                "override_enabled": bool(settings.competition_override_enabled),
                "peak_weeks": int(settings.competition_peak_weeks),
                "taper_days": int(settings.competition_taper_days),
            },
            "time": {
                "set_seconds": float(view.budget.set_seconds),
                "warmup_estimate_minutes": float(view.budget.warmup_estimate_minutes),
                # Minimum-session YAML, fail-fast parsed above:
                # no code default for the warm-up estimate.
                "warmup_set_seconds": float(
                    session_fit["config"]["warmup_set_seconds"]
                ),
            },
            "modifiers": {
                "flare_load_multiplier": float(thresholds.fatigue_load_multiplier),
                "flare_rir_floor": _working_rir(
                    thresholds.back_flare_main_rir, "flare_rir_floor"
                ),
                "mild_flare_rir_floor": _working_rir(
                    thresholds.back_flare_mild_main_rir, "mild_flare_rir_floor"
                ),
                "continuity_short_gap_days": int(thresholds.continuity_short_days),
                "continuity_medium_gap_days": int(thresholds.continuity_medium_days),
                "continuity_long_gap_days": int(thresholds.continuity_long_days),
                "continuity_medium_multiplier": float(thresholds.continuity_medium_multiplier),
                "continuity_long_multiplier": float(thresholds.continuity_long_multiplier),
                "continuity_rir_bump": int(thresholds.continuity_rir_bump),
                "continuity_anchor_max_excess": float(
                    thresholds.continuity_anchor_max_excess
                ),
                "min_factor": float(thresholds.core_min_factor),
                "max_factor": float(thresholds.core_max_factor),
                "automatic_load_stack_floor": float(
                    thresholds.automatic_load_stack_floor
                ),
            },
            # Injury-ceiling bands + per-lift policy: thresholds
            # YAML defaults with any profile override applied in
            # feature resolution; no number is compiled in here or
            # in the core.
            "load_adjustment": thresholds.load_adjustment.as_document(),
        },
    }


def _open_read_only(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--db", required=True, type=Path, help="SQLite database (read-only)")
    parser.add_argument("--date", required=True, help="session date, YYYY-MM-DD")
    parser.add_argument(
        "--session-type", required=True, choices=templates.SESSION_TYPES
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=None,
        help="optional dwell seed (pins the draw; reproducibility is not required)",
    )
    parser.add_argument(
        "--node-budget", type=int, default=None,
        help="override rust_resolver.node_budget profile setting",
    )
    parser.add_argument("--out", type=Path, default=None, help="write here instead of stdout")
    args = parser.parse_args(argv)

    conn = _open_read_only(args.db)
    try:
        document = build_document(
            conn,
            for_date=args.date,
            session_type=args.session_type,
            seed=args.seed,
            node_budget=args.node_budget,
        )
    finally:
        conn.close()
    text = json.dumps(document, indent=2) + "\n"
    if args.out is not None:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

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
  and are derived by the core;
* deload schedule/ledger state travels as raw bounded rows plus the
  full resolved trigger policy in the `deload` block (schema v23,
  issue #98 PR 5), with symptom attribution fields and per-region
  deload policy in the `safety` block; the core derives the due
  scheduled event, acceptance overlay, reactive spinal/local
  triggers, precedence and scope. No applied/suggestion decision
  is stamped here or by the prescriber; ledger writes and human
  copy stay adapter-side. The exporter alone presents `none`
  (no derivation) unless the caller passes a `DeloadContext`;
* read-only deload surfaces build the narrow deload-only document
  (`build_deload_document`, issue #126 item 1) instead: only the
  raw schedule/symptom/set rows and resolved policy the core's
  deload derivation reads, relevance-bounded as that function
  states, for the one-shot `resolver-cli --deload-only` call
  (`prescribe.rust_deload`). No candidate pool or other
  derivation's history list is built;
* read-only volume/under-MEV/exposure surfaces build the narrow
  volume-only document (`build_read_only_volume_document`, issue
  #145) instead: clean working sets, bounded break/deload/exemption
  rows, volume projection, resolved ledger/budget/exposure policy,
  weekly tolerance, under-MEV enablement and bounded known-as-of
  injury facts for the one-shot `resolver-cli --volume-only` call
  (`prescribe.rust_volume`). No candidate pool, session template or
  unrelated resolver state is built;
* volume/exposure/spinal history travels as raw bounded rows plus
  resolved policy in the `volume` block (schema v22, issue #98 PR 4),
  reusing `history.continuity_sets` as the only working-set source;
  the core derives the weekly volume target/done/band, under-MEV
  landmark facts (including injury-blocked groups from the safety
  block's active regions), exposure/MRV/spinal trim facts and the
  scaled spinal spent. No adapter injury-signal, weekly-panel,
  exposure-report or weekly-spinal derivation runs here;
* the e1RM basis per candidate is the production load-base selector
  (`features.e1rm_source.select_load_base`) over the rule context, with the
  engine's continuity-aware decay restated (gap >= 28 days: no decay, the
  continuity modifier owns that absence instead);
* P1 selection facts are resolved the same way: previous choice with its
  taxonomy facts, materialised volume-target key (from the pattern
  registry's configured `volume_key`), primary muscles and provisional
  stimulus rating (`role_quality.stimulus_rating`). Exposure inputs,
  top-set eligibility facts and the continuity gap/anchor are core-derived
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
  distinct exercise. This week's prior scaled cost is core-derived
  from continuity sets and the volume block's spinal policy
  (schema v22). Band factors are YAML policy
  (`PRG-SPINE-001.params`, web-UI `spinal.override`), supplied in
  the document, fail-fast when missing.
* Modifier facts (issue #88): flare level from dated symptom state,
  flare/continuity constants from thresholds and warm-up/time config.
  Readiness is retired (DEC-READINESS-25) and has no field. Issue #98
  PR 1 exports raw calendar facts (block anchor, block-window session/
  measured dates, active break intervals, last session, competition
  date) plus the competition settings; the core derives the block week,
  the continuity gap/anchor (session date, last-used date, basis) and
  competition taper/peak (taper blocks top-set structure only, peak sets
  top RIR 1 — Python has no taper load multiplier).
* Load reduction (schema v7, issue #96 PR A; derivation schema
  v19/v21, issue #98 PRs 2-3): raw safety rows/policy and bounded raw
  history rows are exported; the core derives the injury ceiling and
  per-lift component scores (including the VBT calibration median).
  The factor bands/weights/threshold/component policy travel in
  `settings.load_adjustment` from `thresholds.v1.yaml`, and the
  deload prescription constants travel in `deload.config` from the
  profile-resolved `deload.v1.yaml`, and the trigger policy plus
  raw schedule/ledger rows travel in `deload.policy`/`deload.schedule`
  (schema v23): the core derives scheduled/reactive/scope/acceptance
  and owns the arithmetic, so no Python injury/per-lift/
  deload reducer runs flag-on and nothing can double-apply. The
  The per-lift history reads the candidate group's last working day
  whenever it was plus its prior-baseline window, and VBT rows are
  every velocity-bearing family set: full relevant history, not the
  bounded context frame.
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
  never undulate. Under-MEV landmark facts are core-derived over
  the configured multi-week window (declared-break reset weeks and
  injury-blocked groups included, schema v22); the core owns the
  obligation to add the set.
* Back-flare, load-stack cap and trims (schema v8, issue #96 PR B;
  trim history derivation schema v22, issue #98 PR 4): the
  per-candidate back-flare policy (shared resolver with the
  flag-off engine), bodyweight flag and e1RM decay factor, the
  dated-state flare level/date with the thresholds erector dose, the
  automatic load-stack floor, and the supplied trim policy (profile
  opt-in, exposure guardrails, profile-resolved landmark MRVs,
  PRG-SPINE-001 band factors) are resolved here from YAML; the core
  derives the exposure report facts, MRV prior counts and spinal
  prior cost/mix from the volume block and owns the hold/dose, the
  cap and the trim arithmetic, so no Python back-flare/stack/trim
  reducer runs flag-on. Missing YAML keys fail the export
  (fail-fast).
* Technique/minimum/time fit (schema v9, issue #96 PR C): the
  technique-throttle and minimum-session YAML constants (always
  supplied, missing keys fail the export), the profile's required
  time target, the top-set protect setting, and per-candidate
  supplied-load class / direct-erector / PRG-RIR-001 window /
  rounding-increment facts are resolved here; request state
  (technique scope, minimum target) is stamped by the prescriber.
  The core owns all three stages, so no Python technique/minimum/
  time-fit reducer runs flag-on. An explicitly requested
  accessory-only/minimum session (schema v24) is shaped
  adapter-side by the same minimum-session shape logic (synthetic
  cross-template accessory pool, least-trained ranking, fill to
  the requested target within the accessory set cap); the shaped
  slots/candidates travel as raw facts with the typed
  `session_fit.minimum.accessories_only` request, empty required
  patterns and a non-hinge-day flag, and the core searches,
  omits emptied slots and trims exactly as for any session.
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
* Training history (schema v21, issue #98 PR 3; dwell counters are
  adapter-supplied from schema v22; volume history is schema v22, PR 4):
  the `history`
  block carries bounded raw rows per derivation — candidate working
  days/equivalents, e1RM-window sets, progression-window sets plus
  the latest-load carry-in, per-lift last-day/prior-window sets,
  velocity-bearing family sets and every working set for continuity
  calibration (both full relevant history), candidate e1RM
  overrides/withdrawals — plus the resolved e1RM/decay, progression,
  lift, VBT and continuity policy. Extraction resolves record
  identity only (voided/superseded rows excluded, effective velocity
  resolved); the core derives last-used, basis/decay, load
  facts, per-lift components and both calibration fits, and applies
  calibrated-else-fixed continuity per candidate gap. The document
  stays in memory; snapshots store its hash/diagnostics, not rows.
  Synthetic-store measurement (36 sessions, 1,152 sets): median
  build 178 ms vs 223 ms on the clean v19 base, document 500,495
  vs 130,142 bytes, history block 404,800 bytes.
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
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from strength_coach import settings_profile
from strength_coach.domain.athlete_state import suitability_defaults
from strength_coach.domain.rir import require_working_rir
from strength_coach.domain.rir import target_for as rir_target_for
from strength_coach.features import (
    breaks as breaks_feature,
)
from strength_coach.features import (
    deload as deload_feature,
)
from strength_coach.features import demands as demands_feature
from strength_coach.features import (
    derived as derived_feature,
)
from strength_coach.features import (
    exposure as exposure_feature,
)
from strength_coach.features import (
    injury_signal,
    volume,
)
from strength_coach.prescribe import (
    generator,
    role_quality,
    selection_tax,
    templates,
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
from strength_coach.prescribe import time_fit as time_fit_mod
from strength_coach.prescribe.config import Thresholds
from strength_coach.prescribe.inputs import ConfigBundle
from strength_coach.prescribe.store_view import StoreView
from strength_coach.rules import loader as rules_loader
from strength_coach.rules import registry as rules_registry
from strength_coach.store import queries
from strength_coach.utils import exercises as exercises_mod

#: Input-document schema version this exporter writes. Mechanism, not
#: policy: it names the wire format the Rust core and the validity
#: checker are built for, and an unknown version is rejected, never
#: guessed (see docs/technical/methodology/RUST-RESOLVER-AS-IMPLEMENTED.md).
SCHEMA_VERSION = 35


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
    #: The replaced item's set groups (sets, reps, RIR), for the core to load.
    group_shape: tuple[Mapping[str, Any], ...] = ()

    @property
    def slot_id(self) -> str:
        return f"swap-{int(self.order_index)}"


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
        "volume_target_key": (
            volume.volume_target_key(pattern, registry=registry) if pattern else None
        ),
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





def _history_flags(raw: Any, set_id: Any) -> list[str]:
    """Stored set flags as a typed name list for the wire (schema v21).

    Storage keeps the flags as a JSON list of names; extraction
    parses it here so the core matches on its `SetFlag` type,
    never on a substring of the stored text. The known names are
    defined once in `ingest.clean` (`FLAG_REPS_TYPO` and friends)
    and typed once in the core (`SetFlag`);
    an unrecognised name is preserved verbatim (the core carries
    it as an unknown flag and judges only the ones it knows).
    A malformed stored value fails the export: silently dropping
    it could drop the reps-typo exclusion with it.
    """
    if raw is None or raw == "":
        return []
    if isinstance(raw, (list, tuple)):
        return [str(flag) for flag in raw]
    try:
        parsed = json.loads(str(raw))
    except ValueError as exc:
        raise ValueError(
            f"history set {set_id} flags are not a stored JSON list: {raw!r}"
        ) from exc
    if not isinstance(parsed, list) or not all(
        isinstance(flag, str) for flag in parsed
    ):
        raise ValueError(
            f"history set {set_id} flags are not a stored JSON list: {raw!r}"
        )
    return list(parsed)


def _history_row(row: Mapping[str, Any]) -> dict[str, Any]:
    """One raw clean-set row for the history block (schema v21).

    Extraction resolves only record identity — voided/superseded
    rows never reach the document and velocity is the effective
    reading (set-mean override, else stored mean, else per-rep
    mean) — while every judgement over the rows (basis, dwell,
    progression, components, calibration) is the core's.
    """

    def num(key: str) -> float | None:
        value = row.get(key)
        return None if value is None else float(value)

    velocity = num("override_velocity")
    if velocity is None:
        velocity = num("stored_velocity")
    if velocity is None:
        velocity = num("rep_velocity")
    return {
        "set_id": int(row["set_id"]),
        "session_id": str(row["session_id"]),
        "exercise_id": str(row["exercise_id"]),
        "date": str(row["occurred_on"])[:10],
        "load_kg": num("load_kg"),
        "load_basis": (
            None if row.get("load_basis") is None else str(row["load_basis"])
        ),
        "reps": num("reps"),
        "rir": num("rir"),
        "is_working_set": bool(row["is_working_set"]),
        "flags": _history_flags(row.get("flags"), row.get("set_id")),
        "velocity_mps": velocity,
    }


def _frame_number(value: Any) -> float | None:
    """A nullable numeric frame cell, never NaN."""
    if type(value) is float:
        return None if value != value else value
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _frame_text(value: Any) -> str | None:
    """A nullable text frame cell, with NaN/None read as absent."""
    if value is None:
        return None
    if type(value) is str:
        return value
    try:
        if math.isnan(float(value)):
            return None
    except (TypeError, ValueError):
        pass
    return str(value)


def _history_rows_from_frame(frame: Any) -> list[dict[str, Any]]:
    """History rows from the build's already-loaded clean-set frame.

    The frame carries the same effective velocity columns and flags the
    exporter's SQL path reads; this conversion preserves the override >
    stored > per-rep precedence and turns the ingest-form flag string back
    into the typed name list. Iterating plain column lists avoids the per-row mapping
    materialisation that made a frame conversion slower than the SQL path.
    """
    if frame.empty:
        return []
    columns = [
        "set_id", "session_id", "exercise_id", "date", "load_kg",
        "load_basis", "reps", "rir", "is_working_set", "flags",
        "stored_velocity", "override_velocity", "rep_velocity",
    ]
    rows: list[dict[str, Any]] = []
    append = rows.append
    cells = [
        # Calendar text in bulk; iterating the column would build a Timestamp per row.
        frame[name].to_numpy(dtype="datetime64[D]").astype(str).tolist()
        if name == "date" else frame[name].tolist()
        for name in columns
    ]
    for values in zip(*cells, strict=True):
        (
            set_id, session_id, exercise_id, date_value, load_kg,
            load_basis, reps, rir, is_working_set, raw_flags,
            stored_velocity, override_velocity, rep_velocity,
        ) = values
        velocity = _frame_number(override_velocity)
        if velocity is None:
            velocity = _frame_number(stored_velocity)
        if velocity is None:
            velocity = _frame_number(rep_velocity)
        flag_text = _frame_text(raw_flags)
        append({
            "set_id": int(set_id),
            "session_id": str(session_id),
            "exercise_id": str(exercise_id),
            "date": date_value,
            "load_kg": _frame_number(load_kg),
            "load_basis": _frame_text(load_basis),
            "reps": _frame_number(reps),
            "rir": _frame_number(rir),
            "is_working_set": bool(is_working_set),
            "flags": (
                [] if flag_text is None
                else [part for part in flag_text.split(";") if part]
            ),
            "velocity_mps": velocity,
        })
    return rows


_HISTORY_SET_SQL = (
    "SELECT s.set_id, s.session_id, s.occurred_on, s.exercise_id,"
    " s.load_kg, s.load_basis, s.reps, s.rir, s.is_working_set, s.flags,"
    " s.velocity_mps AS stored_velocity,"
    " (SELECT o.velocity_mps FROM vbt_override o"
    "   WHERE o.set_id = s.set_id AND o.rep_index IS NULL"
    "   AND NOT EXISTS (SELECT 1 FROM vbt_override c"
    "                   WHERE c.supersedes_id = o.override_id)"
    "   ORDER BY o.override_id DESC LIMIT 1) AS override_velocity,"
    " (SELECT AVG(v) FROM ("
    "   SELECT v FROM ("
    "     SELECT r.rep_index AS idx, r.velocity_mps AS v, 0 AS pri"
    "       FROM clean_rep r WHERE r.clean_set_id = s.set_id"
    "     UNION ALL"
    "     SELECT o.rep_index AS idx, o.velocity_mps AS v, 1 AS pri"
    "       FROM vbt_override o"
    "       WHERE o.set_id = s.set_id AND o.rep_index IS NOT NULL"
    "         AND NOT EXISTS (SELECT 1 FROM vbt_override c"
    "                         WHERE c.supersedes_id = o.override_id)"
    "   ) GROUP BY idx HAVING pri = MAX(pri)"
    " )) AS rep_velocity"
    " FROM clean_set s JOIN raw_row r ON r.raw_id = s.raw_id"
    " JOIN session sess ON sess.session_id = s.session_id"
    " WHERE s.voided = 0 AND sess.voided = 0"
    " AND NOT EXISTS (SELECT 1 FROM clean_set child"
    "                 WHERE child.supersedes_id = s.set_id)"
)


def _e1rm_policy_document(thresholds: Thresholds, decay: Any) -> dict[str, Any]:
    """The resolved e1RM/decay policy the core's history derivations read."""
    return {
        "window_days": int(thresholds.e1rm_window_days),
        "robust_window_days": int(thresholds.e1rm_robust_window_days),
        "source": str(thresholds.e1rm_source),
        "max_reliable_reps": int(thresholds.e1rm_max_reliable_reps),
        "max_usable_reps": int(thresholds.e1rm_max_usable_reps),
        "decay": {
            "apply": bool(decay.apply),
            "grace_days": float(decay.grace_days),
            "weekly_decay": float(decay.weekly_decay),
            "max_decay": float(decay.max_decay),
        },
        "plausibility": {
            "enabled": bool(thresholds.plausibility_enabled),
            "reference_days": int(thresholds.plausibility_reference_days),
            "min_sets": int(thresholds.plausibility_min_sets),
            "max_above_reference": float(thresholds.plausibility_max_above_reference),
        },
    }


def _vbt_policy_document(
    vbt: Any, taxonomy: Mapping[str, Any], exercise_ids: set[str],
) -> dict[str, Any]:
    """The resolved VBT policy, with family/target-RIR facts for `exercise_ids`."""
    ids = sorted(exercise_ids)
    target_band = (int(vbt.target_rir_low), int(vbt.target_rir_high))
    return {
        "window_days": int(vbt.window_days),
        "min_sets_lift": int(vbt.min_sets_lift),
        "min_sessions_lift": int(vbt.min_sessions_lift),
        "min_sets_family": int(vbt.min_sets_family),
        "min_distinct_loads": int(vbt.min_distinct_loads),
        "min_load_span": float(vbt.min_load_span),
        "min_load_fraction": float(vbt.min_load_fraction),
        "reps_min": int(vbt.reps_min),
        "reps_max": int(vbt.reps_max),
        "fit_rir_low": int(vbt.fit_rir_low),
        "fit_rir_high": int(vbt.fit_rir_high),
        "outlier_k": float(vbt.outlier_k),
        "outlier_min_group": int(vbt.outlier_min_group),
        "outlier_passes": int(vbt.outlier_passes),
        "pooled_min_sets_per_rep": int(vbt.pooled_min_sets_per_rep),
        "min_distinct_reps": int(vbt.min_distinct_reps),
        "unreliable_exercises": sorted(vbt.unreliable_exercises),
        "family_by_exercise": {
            exercise_id: (
                taxonomy.get(exercise_id, {}).get("vbt_family") or None
            )
            for exercise_id in ids
        },
        "target_rir_by_exercise": {
            exercise_id: {
                "min": _working_rir(
                    rir_target_for(exercise_id, target_band)[0], "vbt target_rir min"
                ),
                "max": _working_rir(
                    rir_target_for(exercise_id, target_band)[1], "vbt target_rir max"
                ),
            }
            for exercise_id in ids
        },
    }


def _fetch_vbt_sets(
    conn: sqlite3.Connection, *, for_date: str, family_members: list[str],
) -> list[dict[str, Any]]:
    """Every velocity-bearing working set of the VBT families, through `for_date`."""
    if not family_members:
        return []
    placeholders = ", ".join("?" for _ in family_members)
    rows = conn.execute(
        _HISTORY_SET_SQL
        + f" AND s.occurred_on <= ? AND s.exercise_id IN ({placeholders})"
        + " ORDER BY s.occurred_on, s.set_id",
        (for_date, *family_members),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = _history_row(dict(row))
        if (
            item["is_working_set"]
            and item["velocity_mps"] is not None
            and item["velocity_mps"] > 0
        ):
            out.append(item)
    return out


def build_vbt_document(
    conn: sqlite3.Connection,
    *,
    for_date: str,
    features: Any | None = None,
    taxonomy: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Export the narrow VBT calibration input for one date (schema v25).

    Read-only status surfaces need only the VBT target ladder. This document
    carries the velocity-bearing VBT family rows and the two policies the
    calibration reads; it omits slots, safety, volume, deload and session-fit
    data, so the core can calibrate without preparing a full resolver request.
    `features` and `taxonomy` may be supplied by a caller that already resolved
    them; otherwise they are resolved here.
    """
    if features is None:
        features = settings_profile.feature_settings(conn, for_date)
    entities = (
        taxonomy if taxonomy is not None else exercises_mod.taxonomy().entities
    )
    family_members = sorted(
        exercise_id
        for exercise_id, props in entities.items()
        if props.get("vbt_family")
    )
    vbt_sets = _fetch_vbt_sets(
        conn, for_date=for_date, family_members=family_members,
    )
    row_exercises = {row["exercise_id"] for row in vbt_sets} | set(family_members)
    return {
        "schema_version": SCHEMA_VERSION,
        "session": {"date": for_date},
        "history": {
            "e1rm_applicable": {
                exercise_id: bool(
                    derived_feature.e1rm_applicable(
                        dict(entities.get(exercise_id, {}))
                    )
                )
                for exercise_id in sorted(row_exercises)
            },
            "e1rm_policy": _e1rm_policy_document(
                features.thresholds, features.decay,
            ),
            "vbt_policy": _vbt_policy_document(
                features.vbt, entities, row_exercises,
            ),
            "vbt_sets": vbt_sets,
        },
    }


def _continuity_policy_document(continuity: Any) -> dict[str, Any]:
    """The profile-resolved continuity fit policy, for every document that fits."""
    return {
        "enabled": bool(continuity.enabled),
        "apply": bool(continuity.apply),
        "min_returns_per_band": int(continuity.min_returns_per_band),
        "min_total_returns": int(continuity.min_total_returns),
        "max_gap_days": int(continuity.max_gap_days),
        "min_ratio": float(continuity.min_ratio),
        "max_ratio": float(continuity.max_ratio),
        "bootstrap_samples": int(continuity.bootstrap_samples),
        "confidence": float(continuity.confidence),
        "max_ci_width": float(continuity.max_ci_width),
        "factor_floor": float(continuity.factor_floor),
        "allow_relax_fixed": bool(continuity.allow_relax_fixed),
        "seed": int(continuity.seed),
    }


def _continuity_tiers_document(thresholds: Thresholds) -> dict[str, Any]:
    """Gap cut-points and fixed multipliers, profile-resolved."""
    return {
        "short_gap_days": int(thresholds.continuity_short_days),
        "medium_gap_days": int(thresholds.continuity_medium_days),
        "long_gap_days": int(thresholds.continuity_long_days),
        "medium_multiplier": float(thresholds.continuity_medium_multiplier),
        "long_multiplier": float(thresholds.continuity_long_multiplier),
    }


def _history_document(
    conn: sqlite3.Connection,
    view: StoreView,
    *,
    taxonomy: Mapping[str, Any],
    thresholds: Thresholds,
    exercise_ids: list[str],
    rir_windows: Mapping[str, Mapping[str, Any] | None],
    for_date: str,
    history_frame: Any | None = None,
) -> dict[str, Any]:
    """Bounded raw training history + resolved policy (schema v22).

    Issue #98 PR 3: last-used, the e1RM basis/decay, load facts,
    per-lift components and the continuity calibration are derived by
    the core from these rows. The dwell counter is host mutable state
    (schema v22): the exporter supplies the current
    `exercise_dwell_state` value raw, without applying the history
    modulo; the exporter only bounds
    each list to what its derivation reads and states the policy
    it resolved (thresholds, profile feature settings, the
    PRG-DP-001 rule params — all fail-fast, never defaulted):

    * `candidate_days`: distinct working days strictly before the
      session per candidate (the last-used date is core-derived;
      voided/superseded rows do not count);
    * `dwell_counts`: the current `exercise_dwell_state` counter per
      candidate, supplied raw (no modulo; an absent row is 0);
    * `e1rm_sets`: working sets of candidates and their history
      equivalents inside the e1RM window;
    * `load_sets`: every set from the last `window_sessions`
      sessions containing a candidate/equivalent, plus the latest
      working-load set as carry-in when it is older;
    * `lift_sets`: working sets on each candidate group's last
      working day and in the prior-baseline window before it,
      however old that day is (the full-history semantics the
      flag-off component compute reads);
    * `vbt_sets`: velocity-bearing working sets of candidates
      with a VBT family and of every family member, full history
      (the recent window is the primary calibration frame, older
      sets the stated fallback);
    * `continuity_sets`: every working set at or before the
      session — return calibration is estimated from old returns,
      so no window bounds it;
    * override/withdrawal rows for candidates effective at or
      before the session.

    The document lives in memory and only its hash/diagnostics
    are snapshotted (issue #98 owner decision 1); no row is
    persisted by the resolver. When `history_frame` is supplied it is the
    build's already-loaded clean-set frame, and the group, continuity and
    candidate-day reads are derived from it instead of querying again.
    """
    state_dwell_counts = view.dwell_counts()
    equivalents_of: dict[str, list[str]] = {}
    for candidate, props in taxonomy.items():
        target = props.get("history_equivalent_of")
        if isinstance(target, str):
            equivalents_of.setdefault(target, []).append(candidate)
    groups = {
        exercise_id: [exercise_id, *equivalents_of.get(exercise_id, ())]
        for exercise_id in exercise_ids
    }
    group_ids = sorted({eid for ids in groups.values() for eid in ids})

    # PRG-DP-001 params are YAML-owned and fail-fast.
    document = rules_loader.load_document_text(view.config.rule_document)
    rule = document.rule("PRG-DP-001")
    if "min_rir_at_top" not in rule.params or "window_sessions" not in rule.check_args:
        raise ValueError(
            "PRG-DP-001 requires min_rir_at_top and window_sessions; "
            "missing rule params fail the export, never default"
        )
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

    def fetch(where: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        rows = conn.execute(
            _HISTORY_SET_SQL + where + " ORDER BY s.occurred_on, s.set_id",
            params,
        ).fetchall()
        return [_history_row(dict(row)) for row in rows]

    # Candidate-group rows (working or not: progression judges
    # comparable working sets inside whole sessions) and the
    # VBT family rows, in one grouped pass.
    family_members = sorted(
        exercise_id
        for exercise_id, props in taxonomy.items()
        if props.get("vbt_family")
    )
    query_ids = sorted(set(group_ids) | set(family_members))
    query_id_set = set(query_ids)
    history_rows: list[dict[str, Any]] | None = None
    if history_frame is not None:
        needed = history_frame
        if not needed.empty:
            needed = needed[needed["date"] <= pd.Timestamp(for_date)]
            needed = needed[
                needed["exercise_id"].isin(query_ids)
                | needed["is_working_set"].astype(bool)
            ]
        history_rows = _history_rows_from_frame(needed)
        group_rows = [
            row for row in history_rows if row["exercise_id"] in query_id_set
        ]
        continuity_sets = [
            row for row in history_rows if row["is_working_set"]
        ]
    else:
        group_rows = []
        if query_ids:
            placeholders = ", ".join("?" for _ in query_ids)
            group_rows = fetch(
                f" AND s.occurred_on <= ? AND s.exercise_id IN ({placeholders})",
                (for_date, *query_ids),
            )
        continuity_sets = fetch(
            " AND s.occurred_on <= ? AND s.is_working_set = 1", (for_date,)
        )
    rows_by_exercise: dict[str, list[dict[str, Any]]] = {}
    for row in group_rows:
        rows_by_exercise.setdefault(row["exercise_id"], []).append(row)

    def group_history(exercise_id: str) -> list[dict[str, Any]]:
        return sorted(
            (
                row
                for eid in groups[exercise_id]
                for row in rows_by_exercise.get(eid, [])
            ),
            key=lambda row: (row["date"], row["set_id"]),
        )

    # Distinct working days strictly before the session, per
    # candidate: the dwell reconstruction's own clean-row rule.
    candidate_days: dict[str, list[str]] = {eid: [] for eid in exercise_ids}
    if history_frame is not None:
        candidate_ids = set(exercise_ids)
        for row in history_rows or []:
            if (
                row["is_working_set"]
                and row["exercise_id"] in candidate_ids
                and row["date"] < for_date
            ):
                candidate_days[row["exercise_id"]].append(row["date"])
        for exercise_id, days in candidate_days.items():
            candidate_days[exercise_id] = sorted(set(days))
    elif exercise_ids:
        placeholders = ", ".join("?" for _ in exercise_ids)
        for row in conn.execute(
            "SELECT DISTINCT exercise_id, occurred_on FROM clean_set"
            " WHERE occurred_on < ? AND is_working_set = 1 AND voided = 0"
            " AND NOT EXISTS (SELECT 1 FROM session sess"
            "                 WHERE sess.session_id = clean_set.session_id"
            "                   AND sess.voided = 1)"
            " AND NOT EXISTS (SELECT 1 FROM clean_set child"
            "                 WHERE child.supersedes_id = clean_set.set_id)"
            f" AND exercise_id IN ({placeholders})"
            " ORDER BY exercise_id, occurred_on",
            (for_date, *exercise_ids),
        ):
            candidate_days[str(row[0])].append(str(row[1])[:10])

    window_start = (
        dt.date.fromisoformat(for_date)
        - dt.timedelta(days=max(
            int(thresholds.e1rm_window_days),
            int(thresholds.plausibility_reference_days)
            if thresholds.plausibility_enabled else 0,
            0,
        ))
    ).isoformat()
    group_id_set = set(group_ids)
    e1rm_sets = [
        row
        for row in group_rows
        if row["exercise_id"] in group_id_set
        and row["is_working_set"]
        and row["date"] >= window_start
    ]

    load_ids: set[int] = set()
    lift_ids: set[int] = set()
    prior_days = int(thresholds.load_adjustment.lift_prior_window_days)
    for exercise_id in exercise_ids:
        history = group_history(exercise_id)
        session_order = list(dict.fromkeys(row["session_id"] for row in history))
        recent = set(session_order[-window_sessions:])
        load_ids.update(
            row["set_id"] for row in history if row["session_id"] in recent
        )
        working_loads = [
            row
            for row in history
            if row["is_working_set"] and row["load_kg"] is not None
        ]
        if working_loads:
            load_ids.add(working_loads[-1]["set_id"])
        working = [row for row in history if row["is_working_set"]]
        if working:
            last_date = working[-1]["date"]
            lift_start = (
                dt.date.fromisoformat(last_date) - dt.timedelta(days=prior_days)
            ).isoformat()
            lift_ids.update(
                row["set_id"] for row in working if row["date"] >= lift_start
            )
    load_sets = [row for row in group_rows if row["set_id"] in load_ids]
    lift_sets = [row for row in group_rows if row["set_id"] in lift_ids]
    family_member_set = set(family_members)
    vbt_sets = [
        row
        for row in group_rows
        if row["exercise_id"] in family_member_set
        and row["is_working_set"]
        and row["velocity_mps"] is not None
        and row["velocity_mps"] > 0
    ]
    overrides = [
        {
            "override_id": int(row["override_id"]),
            "exercise_id": str(row["exercise_id"]),
            "e1rm_kg": float(row["e1rm_kg"]),
            "effective_from": str(row["effective_from"])[:10],
            "expires_on": (
                None
                if row.get("expires_on") is None
                else str(row["expires_on"])[:10]
            ),
            "created_at": str(row["created_at"]),
        }
        for row in view.e1rm_overrides()
        if str(row["exercise_id"]) in exercise_ids
        and str(row["effective_from"])[:10] <= for_date
    ]
    withdrawals = [
        {
            "withdrawal_id": int(row["withdrawal_id"]),
            "exercise_id": str(row["exercise_id"]),
            "effective_from": str(row["effective_from"])[:10],
            "created_at": str(row["created_at"]),
        }
        for row in view.e1rm_override_withdrawals()
        if str(row["exercise_id"]) in exercise_ids
        and str(row["effective_from"])[:10] <= for_date
    ]

    row_exercises = {
        row["exercise_id"]
        for rows in (e1rm_sets, load_sets, lift_sets, vbt_sets, continuity_sets)
        for row in rows
    } | set(group_ids)
    decay = view.features.decay
    vbt = view.features.vbt
    continuity = view.features.continuity
    return {
        "candidate_days": candidate_days,
        "dwell_counts": {
            exercise_id: int(state_dwell_counts.get(exercise_id, 0))
            for exercise_id in exercise_ids
        },
        "equivalents": {
            exercise_id: list(equivalents_of.get(exercise_id, ()))
            for exercise_id in exercise_ids
        },
        "e1rm_applicable": {
            exercise_id: bool(
                derived_feature.e1rm_applicable(
                    dict(taxonomy.get(exercise_id, {}))
                )
            )
            for exercise_id in sorted(row_exercises)
        },
        "e1rm_sets": e1rm_sets,
        "load_sets": load_sets,
        "lift_sets": lift_sets,
        "vbt_sets": vbt_sets,
        "continuity_sets": continuity_sets,
        "overrides": overrides,
        "withdrawals": withdrawals,
        "e1rm_policy": _e1rm_policy_document(thresholds, decay),
        "progression_policy": {
            "min_rir_at_top": int(rule.params["min_rir_at_top"]),
            "window_sessions": window_sessions,
            "scoped_exercise_ids": sorted(scoped & set(exercise_ids)),
            "rep_range_top_by_exercise": {
                exercise_id: (
                    None
                    if rep_ranges.get(exercise_id) is None
                    else int(rep_ranges[exercise_id][1])
                )
                for exercise_id in exercise_ids
            },
        },
        "lift_policy": {"enabled": True},
        "vbt_policy": _vbt_policy_document(
            vbt,
            taxonomy,
            {row["exercise_id"] for row in vbt_sets} | set(exercise_ids),
        ),
        "continuity_policy": _continuity_policy_document(continuity),
    }


def _candidate(
    exercise_id: str,
    *,
    view: StoreView,
    registry: Any,
    tax_config: selection_tax.TaxConfig,
    demand_catalogue: demands_feature.DemandCatalogue,
    thresholds: Thresholds,
    stimulus_rating: int | None,
    spinal_costs: Mapping[str, float],
    spinal_excluded_patterns: Any,
    rir_window: Mapping[str, Any] | None,
) -> dict[str, Any]:
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    entity = taxonomy.get(exercise_id, {})
    pattern = entity.get("pattern")
    pattern = str(pattern) if pattern else None
    tax = tax_config.for_exercise(exercise_id)
    # Dwell/last-used, e1RM basis/decay, load fact and per-lift
    # components are core-derived from the history block
    # (schema v21); the candidate carries taxonomy/request facts.
    return {
        "exercise_id": exercise_id,
        "pattern": pattern,
        "volume_target_key": (
            volume.volume_target_key(pattern, registry=registry) if pattern else None
        ),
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
        # Taxonomy boolean properties that hold (schema v19):
        # injury link clauses and the back-flare scope match on
        # these names in the core.
        "taxonomy_flags": sorted(
            str(key) for key, value in entity.items() if value is True
        ),
        "load_increment_kg": (
            thresholds.increment_for(exercise_id) if entity.get("loadable") else None
        ),
        "stimulus_rating": stimulus_rating,
        "bodyweight": bool(entity.get("bodyweight_type")),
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

def _forced_slot_document(
    forced: ForcedSlot,
    *,
    view: StoreView,
    taxonomy: Mapping[str, Any],
    registry: Any,
    tax_config: selection_tax.TaxConfig,
    demand_catalogue: demands_feature.DemandCatalogue,
    thresholds: Thresholds,
    stimulus_rating: int | None,
    spinal_costs: Mapping[str, float],
    spinal_excluded_patterns: Any,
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
        # Only a swap of a structured item states a shape (schema v29).
        **(
            {"group_shape": [dict(group) for group in forced.group_shape]}
            if forced.group_shape else {}
        ),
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
                stimulus_rating=stimulus_rating,
                spinal_costs=spinal_costs,
                spinal_excluded_patterns=spinal_excluded_patterns,
                rir_window=rir_window,
            )
        ],
    }





def _indirect_document(
    indirect: Mapping[str, Mapping[str, float]] | None,
) -> list[dict[str, Any]]:
    """Indirect-credit mapping as ordered entries (schema v22).

    Order is part of the policy: float accumulation in the core follows
    the exported order, so the mapping travels as a list, not an object
    whose key order a consumer might sort.
    """
    return [
        {
            "group": str(group),
            "targets": [
                {"group": str(target), "weight": float(weight)}
                for target, weight in (targets or {}).items()
            ],
        }
        for group, targets in (indirect or {}).items()
    ]


def _projection_entry(
    exercise_id: str, entity: Mapping[str, Any]
) -> dict[str, Any]:
    """One taxonomy exercise's projection as derivations read it.

    The volume document adds the configured volume-target key;
    the narrow deload document carries this shape as-is. One
    definition, so the two documents cannot project the same
    exercise differently.
    """
    raw_pattern = entity.get("pattern")
    spinal_cost = entity.get("spinal_cost")
    return {
        "label": str(entity.get("display") or exercise_id),
        "pattern": None if raw_pattern is None else str(raw_pattern),
        "primary_muscles": [
            str(muscle) for muscle in entity.get("primary_muscles") or []
        ],
        "taxonomy_flags": sorted(
            str(key) for key, value in entity.items() if value is True
        ),
        "high_fatigue_spinal": bool(entity.get("high_fatigue_spinal")),
        "spinal_cost": None if spinal_cost is None else float(spinal_cost),
    }


def _resolved_injury_config(view: StoreView) -> Any:
    """Profile-resolved injury region/link policy for the core.

    The one resolution both document builders use, structural
    overrides included: a read-only deload answer must judge from
    the same region policy a prescription build would.
    """
    return view.features.injury_config(
        injury_signal.InjuryConfig.from_document(
            view.config.injuries, taxonomy=view.taxonomy
        )
        if view.config.injuries
        else injury_signal.InjuryConfig.load(),
        include_structural_overrides=True,
    )


def _spinal_policy(view: StoreView) -> tuple[dict[str, float], frozenset[str]]:
    """Resolved spinal base costs + excluded patterns.

    PRG-SPINE-001 rule costs merged with profile overrides, YAML
    authoritative and fail-fast: a missing rule param fails the
    export, never defaults. The one resolution both document
    builders use.
    """
    spinal_params = rules_registry.spinal_params(
        generator._spinal_rule(view.config.rule_document)
    )
    costs = {
        **{str(k): float(v) for k, v in spinal_params["costs"].items()},
        **{str(k): float(v) for k, v in view.features.spinal_costs.items()},
    }
    excluded = frozenset(
        str(pattern) for pattern in spinal_params["excluded_patterns"]
    )
    return costs, excluded


def _volume_row_bounds(view: StoreView, for_date: str, exposure_cfg: Any) -> dict[str, Any]:
    """Date bounds the volume-history row queries read.

    One definition shared by the full session volume block and the narrow
    read-only volume document, so both bound breaks, deload dates and
    exemptions to the same union window.
    """
    cfg = view.features.volume
    day = dt.date.fromisoformat(for_date)
    monday = day - dt.timedelta(days=day.weekday())
    under_start = monday - dt.timedelta(weeks=max(1, int(cfg.under_mev_weeks)) - 1)
    acute_start = day - dt.timedelta(days=int(exposure_cfg.acute_days) - 1)
    chronic_end = acute_start - dt.timedelta(days=1)
    chronic_start = chronic_end - dt.timedelta(days=int(exposure_cfg.chronic_days) - 1)
    return {
        "day": day,
        "monday": monday,
        "sunday": monday + dt.timedelta(days=6),
        "window_start": min(under_start, chronic_start).isoformat(),
        "chronic_start": chronic_start,
    }


def _volume_history_rows(
    conn: sqlite3.Connection, view: StoreView, *, for_date: str, bounds: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, Any]]]:
    """Bounded raw volume-history rows: breaks, deload dates and exemptions."""
    window_start = str(bounds["window_start"])
    # Declared breaks intersecting the union window, plus the
    # cancellation closure in both directions: a cancellation row
    # outside the window still cancels a break inside it, and a
    # cancellation inside it still names its target.
    break_rows = view.declared_breaks()
    included: set[int] = {
        int(row["break_id"])
        for row in break_rows
        if str(row["starts_on"])[:10] <= for_date
        and str(row["ends_on"])[:10] >= window_start
    }
    changed = True
    while changed:
        changed = False
        for row in break_rows:
            break_id = int(row["break_id"])
            cancels = row.get("cancels_break_id")
            cancels = None if cancels is None else int(cancels)
            if break_id in included and cancels is not None and cancels not in included:
                included.add(cancels)
                changed = True
            if cancels is not None and cancels in included and break_id not in included:
                included.add(break_id)
                changed = True
    breaks = [
        {
            "break_id": int(row["break_id"]),
            "starts_on": str(row["starts_on"])[:10],
            "ends_on": str(row["ends_on"])[:10],
            "cancels_break_id": (
                None
                if row.get("cancels_break_id") is None
                else int(row["cancels_break_id"])
            ),
        }
        for row in break_rows
        if int(row["break_id"]) in included
    ]

    deload_dates = [
        str(row[0])[:10]
        for row in conn.execute(
            "SELECT applied_on FROM prescription_modifier"
            " WHERE modifier_key = 'MOD-DELOAD-001'"
            " AND applied_on BETWEEN ? AND ?"
            " ORDER BY applied_on, modifier_id",
            (bounds["chronic_start"].isoformat(), for_date),
        ).fetchall()
    ]

    exemptions = [
        {
            "effective_on": str(row["effective_on"])[:10],
            "pattern": str(row["pattern"]),
            "sets": int(row["sets"]),
        }
        for row in view.volume_exemptions(
            start=bounds["monday"].isoformat(), end=bounds["sunday"].isoformat()
        )
    ]
    return breaks, deload_dates, exemptions


def _volume_projection_entry(
    exercise_id: str, entity: Mapping[str, Any], pattern_keys: Mapping[str, str]
) -> dict[str, Any]:
    """One taxonomy exercise's full volume projection as derivations read it."""
    entry = _projection_entry(exercise_id, entity)
    pattern = entry["pattern"]
    if pattern is None or pattern == "":
        volume_key = None
    elif pattern == "unknown":
        volume_key = "unknown"
    else:
        configured = pattern_keys.get(pattern)
        volume_key = None if configured is None else str(configured)
    return {
        "label": entry["label"],
        "pattern": pattern,
        "volume_target_key": volume_key,
        "primary_muscles": entry["primary_muscles"],
        "taxonomy_flags": entry["taxonomy_flags"],
        "high_fatigue_spinal": entry["high_fatigue_spinal"],
        "spinal_cost": entry["spinal_cost"],
    }


def _volume_policy_document(
    view: StoreView,
    exposure_cfg: Any,
    *,
    spinal_costs: Mapping[str, float] | None = None,
    spinal_excluded_patterns: Any = None,
) -> dict[str, Any]:
    """Resolved volume/budget/exposure policy, plus spinal policy when asked."""
    cfg = view.features.volume
    pattern_keys = cfg.pattern_volume_keys
    budget = view.budget
    policy: dict[str, Any] = {
        "volume": {
            "window_weeks": int(cfg.window_weeks),
            "ledger_coverage": str(cfg.ledger_coverage),
            "set_accounting": str(cfg.set_accounting),
            "indirect_by_group": _indirect_document(cfg.indirect_by_group),
            "landmarks": [
                {
                    "group": str(group),
                    "mev": float(landmark[0]),
                    "mav_low": float(landmark[1]),
                    "mav_high": float(landmark[2]),
                    "mrv": float(landmark[3]),
                }
                for group, landmark in (cfg.landmarks or {}).items()
            ],
            "under_mev_weeks": int(cfg.under_mev_weeks),
            "pattern_volume_keys": {
                str(pattern): str(key)
                for pattern, key in sorted(pattern_keys.items())
            },
        },
        "budget": {
            "weekly_target": [
                {"group": str(key), "sets": float(budget.weekly_target[key])}
                for key in cfg.ledger_keys
            ],
            "weekly_target_effective": [
                {"group": str(key), "sets": float(budget.weekly_target_effective[key])}
                for key in cfg.ledger_keys
            ],
            # The accounting the weekly panel judged by: the
            # profile-resolved ledger accounting, not the budget
            # document's own (unprofiled) ledger read.
            "set_accounting": str(cfg.set_accounting),
            "indirect_by_group": _indirect_document(budget.indirect_by_group),
        },
        "exposure": {
            "acute_days": int(exposure_cfg.acute_days),
            "chronic_days": int(exposure_cfg.chronic_days),
            "effort_max_rir": int(exposure_cfg.effort_max_rir),
            "min_sessions": int(exposure_cfg.min_sessions),
            "min_coverage": float(exposure_cfg.min_coverage),
            "high_ratio": float(exposure_cfg.high_ratio),
            "low_ratio": float(exposure_cfg.low_ratio),
            "gap_days": int(exposure_cfg.gap_days),
        },
    }
    if spinal_costs is not None:
        policy["spinal"] = {
            "costs": {
                str(key): float(value)
                for key, value in sorted(spinal_costs.items())
            },
            "excluded_patterns": sorted(
                str(pattern) for pattern in (spinal_excluded_patterns or ())
            ),
        }
    return policy


def _volume_document(
    conn: sqlite3.Connection,
    view: StoreView,
    *,
    for_date: str,
    taxonomy: Mapping[str, Any],
    spinal_costs: Mapping[str, float],
    spinal_excluded_patterns: Any,
) -> dict[str, Any]:
    """Raw volume-history rows + resolved policy (schema v22, #98 PR 4).

    The core derives the weekly volume target/done/band, the under-MEV
    landmark facts (including injury-blocked groups, from the safety
    block's active regions), the exposure/MRV/spinal trim facts and the
    scaled spinal spent from `history.continuity_sets` plus this block.
    No set rows are repeated here: continuity sets already carry every
    clean working set at or before the session. This block adds only
    what continuity sets cannot state — declared-break rows (with
    cancellations), applied-deload dates, current-week volume
    exemptions, the taxonomy projection for every exercise, and the
    resolved volume/budget/exposure/spinal policy. Extraction bounds
    rows to the windows the derivations read and resolves record
    identity only; every judgement is the core's.

    Policy resolution: volume policy is the profile-resolved
    `view.features.volume` (landmarks, accounting, coverage, indirect
    credit, under-MEV window, ledger key lists); budget targets are
    the profile-merged `view.budget` maps in ledger-key order, with
    the profile-resolved set accounting the weekly panel judged by;
    exposure thresholds are the resolved `ExposureConfig`; spinal
    costs merge the PRG-SPINE-001 rule costs with profile overrides.
    The projection's `spinal_cost` is the taxonomy base cost only —
    the core applies the high-fatigue gate, excluded patterns and
    the policy cost overrides, so no resolved cost is duplicated.
    A projection `volume_target_key` of null with a non-null pattern
    states an unregistered pattern: derivations that need the key
    reject it, exactly as the flag-off grouping raises.
    """
    exposure_cfg = exposure_feature.ExposureConfig.from_document(
        view.config.exposure_ratio
    )
    bounds = _volume_row_bounds(view, for_date, exposure_cfg)
    breaks, deload_dates, exemptions = _volume_history_rows(
        conn, view, for_date=for_date, bounds=bounds
    )
    pattern_keys = view.features.volume.pattern_volume_keys
    projection = {
        str(exercise_id): _volume_projection_entry(
            str(exercise_id), taxonomy.get(exercise_id) or {}, pattern_keys
        )
        for exercise_id in sorted(taxonomy)
    }
    return {
        "breaks": breaks,
        "deload_applied_dates": deload_dates,
        "exemptions": exemptions,
        "exercise_projection": projection,
        "policy": _volume_policy_document(
            view,
            exposure_cfg,
            spinal_costs=spinal_costs,
            spinal_excluded_patterns=spinal_excluded_patterns,
        ),
    }


def _under_mev_supplied(view: StoreView) -> dict[str, Any]:
    """Supplied under-MEV policy (schema v22): enablement and dose only.

    Landmark status, averages, reset weeks and injury-blocked groups
    are core-derived from the volume/safety blocks; no group fact
    travels on the wire.
    """
    cfg = view.features.volume
    return {
        "enabled": bool(cfg.under_mev_enabled and cfg.landmarks),
        "add_sets": int(cfg.under_mev_add_sets),
        "allow_main_top_up": bool(cfg.top_up_allow_main),
    }


def _trim_supplied(
    view: StoreView,
    *,
    profile: Mapping[str, Any],
    spinal_rule: Any,
) -> dict[str, Any]:
    """Supplied trim policy (schema v22): opt-ins and guardrails only.

    Exposure signal/ratio/abstain/groups, MRV prior counts and the
    spinal week/prior cost/mix are core-derived from the volume
    block. MRV enablement and landmark MRVs are the profile-resolved
    volume policy, the same resolution under-MEV reads.
    """
    exposure_cfg = exposure_feature.ExposureConfig.from_document(
        view.config.exposure_ratio
    )
    cfg = view.features.volume
    rules_registry.spinal_params(spinal_rule)  # fail-fast YAML check
    return {
        "exposure": {
            "enabled": bool(profile.get("exposure_trim_enabled")),
            "max_sets_per_session": int(
                exposure_cfg.trim_max_sets_per_session
            ),
            "max_sets_per_item": int(exposure_cfg.trim_max_sets_per_item),
            "floor_sets": int(exposure_cfg.trim_floor_sets),
        },
        "mrv": {
            "enabled": bool(cfg.apply_mrv_cap),
            "groups": [
                {"group": str(group), "mrv": int(landmark[3])}
                for group, landmark in (cfg.landmarks or {}).items()
            ],
        },
        "spinal": {
            "cap": float(view.features.spinal_cap),
            "set_factors": [
                dict(band) for band in view.features.spinal_set_factors
            ],
            "intensity_factors": [
                dict(band) for band in view.features.spinal_intensity_factors
            ],
        },
    }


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


def _accessory_shape_facts(
    view: StoreView,
    template: templates.SessionTemplate,
    taxonomy: Mapping[str, Mapping[str, Any]],
    *,
    for_date: str,
    window_days: int,
) -> dict[str, Any]:
    """Each pool slot's pattern and the raw dated pattern history.

    The core ranks the pool by least recently trained from these rows
    (schema v30); nothing is ranked or aggregated here.
    """
    start = (dt.date.fromisoformat(for_date) - dt.timedelta(days=window_days)).isoformat()
    frame = view.clean_sets(start=start, end=for_date)
    history = []
    if not frame.empty:
        for row in frame.itertuples(index=False):
            pattern = (taxonomy.get(str(row.exercise_id)) or {}).get("pattern")
            if pattern:
                history.append({"date": str(row.date)[:10], "pattern": str(pattern)})
    return {
        "slot_patterns": [
            {"slot_id": slot.id, "pattern": minimum_session_mod.slot_pattern(slot, taxonomy)}
            for slot in template.slots
        ],
        "history": history,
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
            # Schema v24 typed explicit accessory-only shape;
            # stamped by the prescriber/exporter request path.
            "accessories_only": False,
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
        "illness_recovery": None,
        "e1rm_window_days": int(thresholds.e1rm_window_days),
    }




def build_read_only_context_document(
    conn: sqlite3.Connection, *, for_date: str, store: StoreView | None = None
) -> dict[str, Any]:
    """Build the narrow read-only programme/injury input for Rust (issue #145).

    This deliberately does not call build_document and never creates template
    candidates, history pools, volume rows or selection inputs. It reuses the
    canonical calendar, DUP and safety fact exporters, with an empty candidate
    list so only bounded symptom/policy facts are included.
    """
    view = store if store is not None else StoreView.from_connection(conn, for_date)
    profile = view.athlete_profile(as_of=for_date) or {}
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    registry = generator._registry_for(view, taxonomy)
    thresholds = view.features.thresholds
    injury_config = _resolved_injury_config(view)
    safety = _safety_document(
        conn,
        for_date=for_date,
        settings_defaults=view.config.settings_defaults,
        injury_config=injury_config,
        registry=registry,
        thresholds=thresholds,
        candidates=[],
        taxonomy=taxonomy,
        deload_lookback_days=int(view.features.deload.local_lookback_days),
    )
    settings = view.resolver_settings
    return {
        "schema_version": SCHEMA_VERSION,
        "date": str(for_date)[:10],
        "calendar": _calendar_facts(
            view, for_date=for_date, profile=profile, thresholds=thresholds
        ),
        "undulation": _undulation_config(view),
        "competition": {
            "override_enabled": bool(settings.competition_override_enabled),
            "peak_weeks": int(settings.competition_peak_weeks),
            "taper_days": int(settings.competition_taper_days),
        },
        "safety": safety,
    }


def build_schedule_document(
    conn: sqlite3.Connection, *, for_date: str, store: StoreView | None = None
) -> dict[str, Any]:
    """Build the narrow ``--schedule-only`` input (issue #157 B2/B3).

    Facts only: recent planned types, each identity's template pools with the fields
    eligibility reads, the raw safety rows and the policy. The core chooses.
    """
    view = store if store is not None else StoreView.from_connection(conn, for_date)
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    registry = generator._registry_for(view, taxonomy)
    policy = generator._policy_for_store(view)
    rotation = templates.rotation_policy(
        view.config.session_types if view.config is not None else None
    )
    settings = view.resolver_settings
    thresholds = view.features.thresholds
    exercise_ids: set[str] = set()

    def key(pattern: str) -> str:
        return volume.volume_target_key(pattern, registry=registry)

    def candidate(exercise_id: str) -> dict[str, Any]:
        exercise_ids.add(exercise_id)
        entity = taxonomy.get(exercise_id, {})
        pattern = str(entity.get("pattern") or "") or None
        return {
            "exercise_id": exercise_id,
            "pattern": pattern,
            "volume_target_key": key(pattern) if pattern else None,
            "primary_muscles": [str(m) for m in entity.get("primary_muscles") or []],
            "taxonomy_flags": sorted(
                str(name) for name, value in entity.items() if value is True
            ),
        }

    session_types = []
    for session_type in templates.SESSION_TYPES:
        template = generator._template_for_store(view, session_type)
        main_slot = generator._main_slot(template, taxonomy)
        default = main_slot.default_exercise if main_slot is not None else None
        session_types.append({
            "session_type": session_type,
            "family": rotation.family_of[session_type],
            "supports": rotation.supports.get(session_type),
            "slots": [
                {
                    "id": slot.id,
                    "essential": bool(slot.essential),
                    "power": bool(slot.power),
                    "permitted_patterns": sorted(
                        generator._permitted_patterns(
                            slot, generator._slot_role(slot, main_slot), policy,
                            main_slot, taxonomy,
                        )
                    ),
                    "candidates": [
                        candidate(exercise_id)
                        for exercise_id in generator._candidate_ids(slot)
                    ],
                }
                for slot in template.slots
            ],
            "choose_one": [
                {"group": str(group), "slot_ids": [str(item) for item in slots]}
                for group, slots in template.choose_one
            ],
            "required_patterns": [
                {
                    "pattern": str(pattern),
                    "volume_target_key": volume.volume_target_key(
                        pattern, registry=registry, unregistered="raw"
                    ),
                }
                for pattern in policy.required_patterns.get(session_type, ())
            ],
            "main_slot_id": main_slot.id if main_slot is not None else None,
            "default_main": candidate(default) if default else None,
        })

    try:
        required_minutes: int | None = int(view.required_target())
    except time_fit_mod.SessionTargetRequired:
        # Only the accessory answer reads it, and that build refuses without one.
        required_minutes = None
    candidates = sorted(exercise_ids)
    dwell_counts = view.dwell_counts()
    return {
        "schema_version": SCHEMA_VERSION,
        "date": str(for_date)[:10],
        "recent_session_types": [
            str(day["planned_type"])
            for day in view.training_days(end=for_date, with_exercises=False)
            if day.get("planned_type")
        ],
        "pool_aware": bool(settings.enabled),
        "rotation": {
            "window_sessions": rotation.window_sessions,
            "families": [
                {"family": family, "target": rotation.targets[family]}
                for family in rotation.families
            ],
        },
        "session_types": session_types,
        "safety": _safety_document(
            conn,
            for_date=for_date,
            settings_defaults=view.config.settings_defaults,
            injury_config=_resolved_injury_config(view),
            registry=registry,
            thresholds=thresholds,
            candidates=candidates,
            taxonomy=taxonomy,
            deload_lookback_days=int(view.features.deload.local_lookback_days),
        ),
        "eligibility": {
            "require_can_do": bool(settings.require_can_do),
            "unrated_mode": str(settings.unrated_mode),
            "will_do_blocks": bool(settings.will_do_blocks),
            "feels_bad_blocks": bool(settings.feels_bad_blocks),
        },
        "dwell": {
            "target": int(settings.dwell_target),
            "counts": {
                exercise_id: int(dwell_counts[exercise_id])
                for exercise_id in candidates
                if exercise_id in dwell_counts
            },
        },
        "fallback": {
            "targets_minutes": [
                int(v) for v in view.features.minimum_session.targets_minutes
            ],
            "required_minutes": required_minutes,
        },
    }


def _exercise_link_document(clause: Any) -> dict[str, Any]:
    """One injury-region link clause as the core reads it."""
    return {
        "patterns": list(clause.patterns),
        "muscles": list(clause.muscles),
        "flags": list(clause.flags),
        "exercises": list(clause.exercises),
    }


def _narrow_working_sets(
    conn: sqlite3.Connection,
    for_date: str,
    *,
    measures: tuple[str, ...],
    start: str = "0000-01-01",
) -> list[dict[str, Any]]:
    """Clean working sets in [start, for_date] for the narrow documents.

    Set identity, session, exercise, date and the working-set flag, plus
    only the numeric `measures` the target derivation reads. Warm-up rows
    are never selected; voided, superseded and voided-session rows are
    excluded exactly as the full history export excludes them.
    """
    if not set(measures) <= {"load_kg", "reps", "rir"}:
        raise ValueError(f"unknown set measures {measures!r}")
    columns = "".join(f", s.{name}" for name in measures)
    rows = []
    for row in conn.execute(
        f"SELECT s.set_id, s.session_id, s.occurred_on, s.exercise_id{columns}, "
        "s.is_working_set FROM clean_set s "
        "JOIN raw_row r ON r.raw_id = s.raw_id "
        "JOIN session sess ON sess.session_id = s.session_id "
        "WHERE s.voided = 0 AND sess.voided = 0 "
        "AND NOT EXISTS (SELECT 1 FROM clean_set child "
        "WHERE child.supersedes_id = s.set_id) "
        "AND s.occurred_on >= ? AND s.occurred_on <= ? AND s.is_working_set = 1 "
        "ORDER BY s.occurred_on, s.set_id",
        (start, for_date),
    ):
        rows.append({
            "set_id": int(row["set_id"]),
            "session_id": str(row["session_id"]),
            "exercise_id": str(row["exercise_id"]),
            "date": str(row["occurred_on"])[:10],
            **{
                name: None if row[name] is None else float(row[name])
                for name in measures
            },
            "is_working_set": bool(row["is_working_set"]),
        })
    return rows


def build_read_only_spinal_document(
    conn: sqlite3.Connection, *, for_date: str, store: StoreView | None = None
) -> dict[str, Any]:
    """The narrow weekly spinal-cost input (issue #145).

    This ISO week's working sets through `for_date`, the classification of
    the exercises in them, and the effective spinal policy. Never calls
    `build_document`; the core applies every gate and factor.
    """
    view = store if store is not None else StoreView.from_connection(conn, for_date)
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    day = dt.date.fromisoformat(for_date)
    sets = _narrow_working_sets(
        conn,
        day.isoformat(),
        measures=("load_kg", "reps", "rir"),
        start=(day - dt.timedelta(days=day.weekday())).isoformat(),
    )
    costs, excluded = _spinal_policy(view)
    exercises: dict[str, Any] = {}
    for exercise_id in sorted({row["exercise_id"] for row in sets}):
        entity = dict(taxonomy.get(exercise_id) or {})
        entry = _projection_entry(exercise_id, entity)
        exercises[exercise_id] = {
            "pattern": entry["pattern"],
            "high_fatigue_spinal": entry["high_fatigue_spinal"],
            "spinal_cost": entry["spinal_cost"],
            "e1rm_applicable": bool(derived_feature.e1rm_applicable(entity)),
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "date": day.isoformat(),
        "sets": sets,
        "exercises": exercises,
        "max_usable_reps": int(view.features.thresholds.e1rm_max_usable_reps),
        "policy": {
            "costs": {key: float(value) for key, value in sorted(costs.items())},
            "excluded_patterns": sorted(excluded),
        },
        "cap": float(view.features.spinal_cap),
        "set_factors": [dict(band) for band in view.features.spinal_set_factors],
        "intensity_factors": [
            dict(band) for band in view.features.spinal_intensity_factors
        ],
    }


def build_read_only_continuity_document(
    conn: sqlite3.Connection, *, for_date: str, store: StoreView | None = None
) -> dict[str, Any]:
    """The narrow continuity-calibration input (issue #145).

    Every working set through `for_date` (returns are estimated from old
    gaps, so no window bounds it) and the effective fit policy. Never calls
    `build_document`.
    """
    view = store if store is not None else StoreView.from_connection(conn, for_date)
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    day = dt.date.fromisoformat(for_date).isoformat()
    sets = _narrow_working_sets(conn, day, measures=("load_kg", "reps", "rir"))
    thresholds = view.features.thresholds
    return {
        "schema_version": SCHEMA_VERSION,
        "date": day,
        "sets": sets,
        "e1rm_applicable": {
            exercise_id: bool(
                derived_feature.e1rm_applicable(
                    dict(taxonomy.get(exercise_id) or {})
                )
            )
            for exercise_id in sorted({row["exercise_id"] for row in sets})
        },
        "max_usable_reps": int(thresholds.e1rm_max_usable_reps),
        "tiers": _continuity_tiers_document(thresholds),
        "policy": _continuity_policy_document(view.features.continuity),
    }


def _volume_injury_facts(
    conn: sqlite3.Connection, injury_config: Any, for_date: str
) -> dict[str, Any]:
    """Bounded injury facts the under-MEV blocked-group derivation reads.

    Configured regions travel in configured order with their direct-link
    clauses; symptom rows are the known-as-of rows (declared and recorded on
    or before the session date) the core's active-region rule reads.
    """
    regions = list(injury_config.regions.values())
    if not regions:
        raise ValueError("injuries config missing configured regions")
    names = [rule.region for rule in regions]
    placeholders = ", ".join("?" for _ in names)
    symptom_rows = [
        {
            "log_id": int(row["log_id"]),
            "region": str(row["region"]).lower(),
            "logged_on": str(row["logged_on"])[:10],
            "recorded_on": queries.recorded_day(row["created_at"]),
            "timing": str(row["timing"]),
            "level": int(row["level"]),
        }
        for row in conn.execute(
            "SELECT log_id, region, logged_on, created_at, timing, level "
            f"FROM symptom_log WHERE lower(region) IN ({placeholders}) "
            "AND logged_on <= ? AND date(created_at, 'localtime') <= ? "
            "ORDER BY log_id",
            (*names, for_date, for_date),
        )
    ]
    return {
        "symptom_rows": symptom_rows,
        "injury_regions": [
            {
                "region": rule.region,
                "signal_enabled": bool(rule.signal_enabled),
                "max_entry_age_days": int(rule.max_entry_age_days),
                "direct": _exercise_link_document(rule.direct),
            }
            for rule in regions
        ],
    }


def build_read_only_volume_document(
    conn: sqlite3.Connection, *, for_date: str, store: StoreView | None = None
) -> dict[str, Any]:
    """Build the narrow read-only volume-history input for Rust (issue #145).

    This deliberately does not call `build_document`, build candidate pools,
    export a session template or copy a full resolver document: it queries only
    the clean working sets, volume-policy rows, volume projection and bounded
    injury facts the weekly-volume, under-MEV and exposure derivations read.
    Python extracts rows and resolves policy; Rust derives every judgement.
    """
    view = store if store is not None else StoreView.from_connection(conn, for_date)
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    exposure_cfg = exposure_feature.ExposureConfig.from_document(
        view.config.exposure_ratio
    )
    injury_config = _resolved_injury_config(view)
    bounds = _volume_row_bounds(view, for_date, exposure_cfg)
    day = bounds["day"].isoformat()
    breaks, deload_dates, exemptions = _volume_history_rows(
        conn, view, for_date=day, bounds=bounds
    )
    pattern_keys = view.features.volume.pattern_volume_keys
    projection: dict[str, Any] = {}
    for exercise_id in sorted(taxonomy):
        entry = _volume_projection_entry(
            str(exercise_id), taxonomy.get(exercise_id) or {}, pattern_keys
        )
        projection[str(exercise_id)] = {
            "pattern": entry["pattern"],
            "volume_target_key": entry["volume_target_key"],
            "primary_muscles": entry["primary_muscles"],
            "taxonomy_flags": entry["taxonomy_flags"],
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "date": day,
        "continuity_sets": _narrow_working_sets(conn, day, measures=("rir",)),
        "breaks": breaks,
        "deload_applied_dates": deload_dates,
        "exemptions": exemptions,
        "exercise_projection": projection,
        "policy": _volume_policy_document(view, exposure_cfg),
        "tolerance": float(view.budget.tolerance),
        "under_mev_enabled": bool(_under_mev_supplied(view)["enabled"]),
        "injury": _volume_injury_facts(conn, injury_config, day),
    }


_CONSTRAINT_QUERY = (
    "SELECT constraint_id, supersedes_constraint_id, retired, kind, region, "
    "severity, forbidden_exercises, forbidden_patterns, since, settled_on, "
    "created_at FROM athlete_constraint ORDER BY constraint_id"
)


def _constraint_record(row: Any) -> dict[str, Any]:
    """One stored constraint row as the core reads it."""
    return {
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
        "settled_on": str(row["settled_on"])[:10] if row["settled_on"] else None,
        "recorded_on": queries.recorded_day(row["created_at"]),
    }


def _optional_flag(value: Any) -> bool | None:
    return None if value is None else bool(value)


def build_plan_review_facts(
    conn: sqlite3.Connection,
    *,
    for_date: str,
    items: Sequence[Mapping[str, Any]],
    config: ConfigBundle,
    taxonomy: exercises_mod.Taxonomy,
) -> dict[str, Any]:
    """The facts the core judges an amended plan from (schema v33).

    Stored records and plan values as they are; the core decides which constraint is in
    force, which rating applies and what the figures are.
    """
    ids = sorted({str(item.get("exercise_id")) for item in items if item.get("exercise_id")})
    entities = taxonomy.entities
    minimum = minimum_session_mod.MinimumSessionConfig.from_document(config.minimum_session)
    ratings: list[dict[str, Any]] = []
    if ids:
        placeholders = ", ".join("?" for _ in ids)
        for row in conn.execute(
            "SELECT exercise_id, rated_on, can_do, will_do, feels_bad "
            f"FROM exercise_suitability WHERE exercise_id IN ({placeholders}) "
            "ORDER BY exercise_id, rated_on",
            ids,
        ):
            ratings.append({
                "exercise_id": str(row["exercise_id"]),
                "rated_on": str(row["rated_on"])[:10],
                "can_do": _optional_flag(row["can_do"]),
                "will_do": _optional_flag(row["will_do"]),
                "feels_bad": _optional_flag(row["feels_bad"]),
            })

    def plan_item(item: Mapping[str, Any]) -> dict[str, Any]:
        exercise_id = str(item.get("exercise_id") or "")
        pattern = (entities.get(exercise_id) or {}).get("pattern")
        rest = item.get("rest_s")
        return {
            "exercise_id": exercise_id,
            "pattern": str(pattern) if pattern else None,
            "sets": int(item.get("sets") or 0),
            "rest_s": None if rest is None else int(rest),
            "warmup_sets": len(item.get("warmup") or ()),
            "load_kg": item.get("load_kg"),
            "e1rm_kg": item.get("e1rm_kg"),
            "groups": [
                {"sets": int(group.get("sets") or 0), "load_kg": group.get("load_kg")}
                for group in item.get("set_groups") or []
            ],
        }

    return {
        "date": for_date,
        "constraint_rows": [
            _constraint_record(row) for row in conn.execute(_CONSTRAINT_QUERY)
        ],
        "suitability_rows": ratings,
        "suitability_defaults": suitability_defaults(config.settings_defaults),
        "set_seconds": int(minimum.set_seconds),
        "warmup_set_seconds": int(minimum.warmup_set_seconds),
        "plan_items": [plan_item(item) for item in items],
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
    deload_lookback_days: int,
    settings_defaults: Mapping[str, Any] | None,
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
    * symptom rows in the local-deload lookback window
      (`deload_lookback_days` before the session through the day
      after it, for the next-morning exposure reading), with their
      attribution fields (schema v23) — the union bound covers
      every row the local trigger can read;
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
        or injury_config.load_weight_direct is None
        or injury_config.load_weight_indirect is None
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
            "recorded_on": queries.recorded_day(row["created_at"]),
            "timing": str(row["timing"]),
            "level": int(row["level"]),
            "attributed_session_id": row["attributed_session_id"],
            "attributed_exercise_id": row["attributed_exercise_id"],
            "attribution_confidence": row["attribution_confidence"],
        }

    symptom_columns = (
        "log_id, region, logged_on, created_at, timing, level, "
        "attributed_session_id, attributed_exercise_id, attribution_confidence"
    )

    for row in conn.execute(
        f"SELECT {symptom_columns} "
        f"FROM symptom_log WHERE lower(region) IN ({placeholders}) "
        f"AND logged_on >= ? AND logged_on <= ? ORDER BY log_id",
        (*region_names, window_start, for_date),
    ):
        add_symptom(row)
    # Local-deload lookback union (schema v23): every row the
    # local trigger can read, including the next-morning reading
    # for an exposure on the session date.
    local_start = (
        dt.date.fromisoformat(for_date)
        - dt.timedelta(days=int(deload_lookback_days))
    ).isoformat()
    local_end = (
        dt.date.fromisoformat(for_date) + dt.timedelta(days=1)
    ).isoformat()
    for row in conn.execute(
        f"SELECT {symptom_columns} "
        f"FROM symptom_log WHERE lower(region) IN ({placeholders}) "
        f"AND logged_on >= ? AND logged_on <= ? ORDER BY log_id",
        (*region_names, local_start, local_end),
    ):
        add_symptom(row)
    for region in region_names:
        # Carry-ins: latest dated row and latest known-as-of row
        # on or before the date, wherever they fall.
        for known_as_of in (False, True):
            clause = "AND date(created_at, 'localtime') <= ?" if known_as_of else ""
            params: tuple[Any, ...] = (
                (region, for_date, for_date) if known_as_of else (region, for_date)
            )
            row = conn.execute(
                f"SELECT {symptom_columns} "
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
    for row in conn.execute(_CONSTRAINT_QUERY):
        constraint_by_id[int(row["constraint_id"])] = _constraint_record(row)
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
                "label": str(rule.label),
                "signal_enabled": bool(rule.signal_enabled),
                "deload_enabled": bool(rule.deload_enabled),
                "attribution_scope_enabled": bool(
                    rule.attribution_scope_enabled
                ),
                "min_session_load": int(rule.min_session_load),
                "max_entry_age_days": int(rule.max_entry_age_days),
                "direct": link(rule.direct),
                "indirect": link(rule.indirect),
                "irritants": link(rule.irritants),
            }
            for rule in regions
        ],
        "load_weights": {
            "direct": int(injury_config.load_weight_direct),
            "indirect": int(injury_config.load_weight_indirect),
        },
        "load_ceiling": {
            "direct": float(injury_config.ceiling_direct),
            "indirect": float(injury_config.ceiling_indirect),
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
        "suitability_defaults": suitability_defaults(settings_defaults),
        "athlete_state_recorded": bool(
            queries.athlete_constraints(conn, as_of=for_date)
            or queries.exercise_suitability(conn, as_of=for_date)
        ),
        "patterns": {
            pattern: {"enabled": bool(entry.enabled), "power": bool(entry.power)}
            for pattern, entry in sorted(registry.entries.items())
        },
    }


def _deload_document(
    conn: sqlite3.Connection,
    view: StoreView,
    *,
    for_date: str,
    profile: Mapping[str, Any],
    context: deload_feature.DeloadContext,
) -> dict[str, Any]:
    """Raw deload schedule/ledger rows + resolved policy (v23, #125).

    The core derives the due scheduled occurrence, the acceptance
    overlay, deferral presentability, the reactive spinal/local
    triggers, precedence and scope from these facts; no decision
    is resolved here. Bounds:

    * breaks: every declared-break row that can cover the session
      or shift the anchor (starts on/before the session, ends
      on/after the block anchor), plus the cancellation closure
      in both directions;
    * postponements/decisions: ledger rows recorded at or before
      the session date, in ledger order (the append-only ledgers
      are small; the date bound is the stated bound);
    * a frozen schedule (queued build) replaces the live rows
      verbatim, so the build derives from the state the owner
      answered.

    Policy is the profile-resolved `view.features.deload`: every
    trigger threshold and the arithmetic constants, fail-fast
    from YAML/profile resolution, no code default.
    """
    cfg = view.features.deload
    if context.frozen_schedule is not None:
        frozen = context.frozen_schedule
        breaks = [dict(row) for row in frozen.get("breaks") or []]
        postponements = [dict(row) for row in frozen.get("postponements") or []]
        decisions = [dict(row) for row in frozen.get("decisions") or []]
    else:
        rows = deload_feature.schedule_rows(
            conn, for_date, profile.get("block_start_date")
        )
        breaks = rows["breaks"]
        postponements = rows["postponements"]
        decisions = rows["decisions"]
    return {
        "config": {
            "set_reduction": int(cfg.set_reduction),
            "minimum_sets": int(cfg.minimum_sets),
            "include_essential": bool(cfg.include_essential),
            "load_multiplier": float(cfg.load_multiplier),
            "rir_add": int(cfg.rir_add),
            "primary_rir_cap": _working_rir(
                cfg.primary_rir_cap, "deload primary_rir_cap"
            ),
        },
        "policy": {
            "enabled": bool(cfg.enabled),
            "scheduled": {
                "enabled": bool(cfg.scheduled_enabled),
                "every_weeks": int(cfg.every_weeks),
            },
            "reactive": {
                "enabled": bool(cfg.reactive_enabled),
                "consecutive_weeks": int(cfg.reactive_weeks),
                "consecutive_flares": int(cfg.reactive_flares),
                "local": {
                    "enabled": bool(cfg.local_enabled),
                    "scope": str(cfg.local_scope),
                    "lookback_days": int(cfg.local_lookback_days),
                    "scope_confidences": list(cfg.local_scope_confidences),
                },
            },
        },
        "schedule": {
            "presentation": context.presentation,
            "issuance_id": context.issuance_id,
            "pending_owner_decision": context.pending_owner_decision,
            "pending_event_id": context.pending_event_id,
            "breaks": breaks,
            "postponements": postponements,
            "decisions": decisions,
        },
    }


def _link_matches_taxonomy(
    clause: Any, exercise_id: str, entity: Mapping[str, Any]
) -> bool:
    """Whether one region link clause names a taxonomy exercise.

    Extraction bounding only: this decides which set rows and
    projection entries can move the local trigger, so it must be
    a superset of the core's own link matching over the same
    clauses and projection facts (exercise id, pattern, primary
    muscle, true taxonomy flag). The judgement itself — weights,
    exposure runs, scope — stays in the core.
    """
    if exercise_id in clause.exercises:
        return True
    pattern = entity.get("pattern")
    if pattern is not None and str(pattern) in clause.patterns:
        return True
    muscles = {str(muscle) for muscle in entity.get("primary_muscles") or []}
    if muscles & set(clause.muscles):
        return True
    flags = {str(key) for key, value in entity.items() if value is True}
    return bool(flags & set(clause.flags))


def build_deload_document(
    conn: sqlite3.Connection,
    *,
    for_date: str,
    context: deload_feature.DeloadContext,
    store: StoreView | None = None,
) -> dict[str, Any]:
    """Build the narrow deload-only document (issue #126 item 1).

    Only the raw rows and resolved policy the core's deload
    derivation reads — no session template, candidate pools or
    other derivation's history lists, and no session-time target
    or other prescription prerequisite. Policy resolution is the
    same code a prescription document uses (`_deload_document`,
    `_resolved_injury_config`, `_spinal_policy`, the profile
    thresholds), so the standing-state answer judges from exactly
    the policy a build would; missing YAML keys fail the export,
    never default. Bounds:

    * schedule/ledger rows: `_deload_document`'s stated bounds,
      presentation and pending overlay from `context`;
    * symptom rows: deload-enabled regions only — every row in
      the local lookback window through the day after `for_date`
      (the next-morning exposure reading) plus the latest row at
      or before `for_date` per region (the standing latest
      reading, however old). Rows for regions the local trigger
      never reads do not travel;
    * working sets: clean working sets at or before `for_date`
      that can move a trigger. The spinal trigger's costed weeks
      and uncostable evidence span the whole history (its
      evaluation counts every costed week), so its bound is by
      exercise relevance, not date: every set of a
      high-fatigue-spinal exercise and of an exercise absent from
      the taxonomy (uncostable evidence — absence from the
      projection must mean exactly that). Region-linked sets
      travel inside the local lookback window, the only window
      the local trigger reads. Slim columns only: no velocity
      resolution, flags or load basis, which judge other stages;
    * exercise projection: every high-fatigue or region-linked
      taxonomy exercise (the spinal/local scopes name them
      whether or not they were performed) plus every exercise
      appearing in the set rows;
    * injury regions: every configured region in configured
      order, slimmed to the deload policy fields; load weights
      from the same resolved config. Safety policy the deload
      derivation never reads (load ceiling, flare boundary) is
      not required here — a prescription build still fails fast
      on it, a standing-state display does not inherit that
      prerequisite.

    Read-only: nothing is written.
    """
    view = store if store is not None else StoreView.from_connection(conn, for_date)
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    profile = view.athlete_profile(as_of=for_date) or {}
    thresholds = view.features.thresholds
    injury_config = _resolved_injury_config(view)
    if (
        injury_config.load_weight_direct is None
        or injury_config.load_weight_indirect is None
        or not injury_config.regions
    ):
        raise ValueError(
            "injuries config missing required deload policy: "
            "load_weights and configured regions"
        )
    regions = list(injury_config.regions.values())
    deload_regions = [rule for rule in regions if rule.deload_enabled]
    lookback_days = int(view.features.deload.local_lookback_days)
    day = dt.date.fromisoformat(for_date)
    local_start = (day - dt.timedelta(days=lookback_days)).isoformat()
    local_end = (day + dt.timedelta(days=1)).isoformat()

    # Symptom rows for deload-enabled regions: lookback window
    # through the next morning, plus the latest carry-in per
    # region. Same stored-row shape the safety block exports,
    # minus the recorded-on date the deload derivation never reads.
    symptom_by_id: dict[int, dict[str, Any]] = {}

    def add_symptom(row: Any) -> None:
        symptom_by_id[int(row["log_id"])] = {
            "log_id": int(row["log_id"]),
            "region": str(row["region"]).lower(),
            "logged_on": str(row["logged_on"])[:10],
            "timing": str(row["timing"]),
            "level": int(row["level"]),
            "attributed_session_id": row["attributed_session_id"],
            "attributed_exercise_id": row["attributed_exercise_id"],
            "attribution_confidence": row["attribution_confidence"],
        }

    symptom_columns = (
        "log_id, region, logged_on, timing, level, "
        "attributed_session_id, attributed_exercise_id, attribution_confidence"
    )
    if deload_regions:
        names = [rule.region for rule in deload_regions]
        placeholders = ", ".join("?" for _ in names)
        for row in conn.execute(
            f"SELECT {symptom_columns} "
            f"FROM symptom_log WHERE lower(region) IN ({placeholders}) "
            "AND logged_on >= ? AND logged_on <= ? ORDER BY log_id",
            (*names, local_start, local_end),
        ):
            add_symptom(row)
        for name in names:
            row = conn.execute(
                f"SELECT {symptom_columns} "
                "FROM symptom_log WHERE lower(region) = ? AND logged_on <= ? "
                "ORDER BY logged_on DESC, log_id DESC LIMIT 1",
                (name, for_date),
            ).fetchone()
            if row is not None:
                add_symptom(row)

    # Exercise relevance for the set/projection bounds.
    spinal_ids = sorted(
        str(exercise_id)
        for exercise_id, entity in taxonomy.items()
        if (entity or {}).get("high_fatigue_spinal")
    )
    linked_ids = sorted(
        str(exercise_id)
        for exercise_id, entity in taxonomy.items()
        if any(
            _link_matches_taxonomy(clause, str(exercise_id), entity or {})
            for rule in deload_regions
            for clause in (rule.direct, rule.indirect)
        )
    )
    taxonomy_ids = sorted(str(exercise_id) for exercise_id in taxonomy)

    def marks(values: list[str]) -> str:
        return ", ".join("?" for _ in values)

    # Relevance-bounded working sets, slim columns, clean-row
    # identity resolved exactly as the history block resolves it
    # (voided/superseded rows never travel). Order is the
    # continuity order, so per-exposure float accumulation in the
    # core sees the same sequence a full document would give it.
    relevance = [f"s.exercise_id NOT IN ({marks(taxonomy_ids)})"] \
        if taxonomy_ids else ["1 = 1"]
    params: list[Any] = [for_date, *taxonomy_ids]
    if spinal_ids:
        relevance.append(f"s.exercise_id IN ({marks(spinal_ids)})")
        params.extend(spinal_ids)
    if linked_ids:
        relevance.append(
            f"(s.occurred_on >= ? AND s.exercise_id IN ({marks(linked_ids)}))"
        )
        params.extend([local_start, *linked_ids])
    working_sets = [
        {
            "session_id": str(row["session_id"]),
            "exercise_id": str(row["exercise_id"]),
            "date": str(row["occurred_on"])[:10],
            "load_kg": None if row["load_kg"] is None else float(row["load_kg"]),
            "reps": None if row["reps"] is None else float(row["reps"]),
            "rir": None if row["rir"] is None else float(row["rir"]),
        }
        for row in conn.execute(
            "SELECT s.session_id, s.exercise_id, s.occurred_on,"
            " s.load_kg, s.reps, s.rir"
            " FROM clean_set s"
            " JOIN session sess ON sess.session_id = s.session_id"
            " WHERE s.voided = 0 AND sess.voided = 0"
            " AND NOT EXISTS (SELECT 1 FROM clean_set child"
            "                 WHERE child.supersedes_id = s.set_id)"
            " AND s.is_working_set = 1 AND s.occurred_on <= ?"
            f" AND ({' OR '.join(relevance)})"
            " ORDER BY s.occurred_on, s.set_id",
            params,
        )
    ]

    projection_ids = sorted(
        set(spinal_ids)
        | set(linked_ids)
        | {row["exercise_id"] for row in working_sets}
    )
    spinal_costs, spinal_excluded = _spinal_policy(view)
    anchor_raw = profile.get("block_start_date")

    def link(clause: Any) -> dict[str, Any]:
        return {
            "patterns": list(clause.patterns),
            "muscles": list(clause.muscles),
            "flags": list(clause.flags),
            "exercises": list(clause.exercises),
        }

    return {
        "schema_version": SCHEMA_VERSION,
        "date": for_date,
        "block_start_date": str(anchor_raw)[:10] if anchor_raw else None,
        "deload": _deload_document(
            conn, view, for_date=for_date, profile=profile, context=context
        ),
        "symptom_rows": [symptom_by_id[key] for key in sorted(symptom_by_id)],
        "injury_regions": [
            {
                "region": rule.region,
                "label": str(rule.label),
                "deload_enabled": bool(rule.deload_enabled),
                "attribution_scope_enabled": bool(
                    rule.attribution_scope_enabled
                ),
                "min_session_load": int(rule.min_session_load),
                "max_entry_age_days": int(rule.max_entry_age_days),
                "direct": link(rule.direct),
                "indirect": link(rule.indirect),
            }
            for rule in regions
        ],
        "load_weights": {
            "direct": int(injury_config.load_weight_direct),
            "indirect": int(injury_config.load_weight_indirect),
        },
        "working_sets": working_sets,
        "e1rm_applicable": {
            exercise_id: bool(
                derived_feature.e1rm_applicable(
                    dict(taxonomy.get(exercise_id, {}))
                )
            )
            for exercise_id in sorted(
                {row["exercise_id"] for row in working_sets}
            )
        },
        "e1rm_max_usable_reps": int(thresholds.e1rm_max_usable_reps),
        "exercise_projection": {
            exercise_id: _projection_entry(
                exercise_id, taxonomy.get(exercise_id) or {}
            )
            for exercise_id in projection_ids
            if exercise_id in taxonomy
        },
        "spinal": {
            "cap": float(view.features.spinal_cap),
            "set_factors": [dict(b) for b in view.features.spinal_set_factors],
            "intensity_factors": [
                dict(b) for b in view.features.spinal_intensity_factors
            ],
            "costs": {
                str(key): float(value)
                for key, value in sorted(spinal_costs.items())
            },
            "excluded_patterns": sorted(spinal_excluded),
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
    history_frame: Any | None = None,
    forced_slot: ForcedSlot | None = None,
    deload_context: deload_feature.DeloadContext | None = None,
    accessory_target_minutes: int | None = None,
    request_catalogue: bool = False,
) -> dict[str, Any]:
    """Resolve one input document from an open connection.

    Read-only: nothing is written. `store` is the caller's already-resolved
    view (the flagged prescriber's build shares its one configuration read);
    without it a view is resolved from the connection for `for_date`.
    `history_frame` is the build's already-loaded clean-set frame; when
    supplied, the history block is derived from it (effective velocities and
    flags included) instead of querying the clean-set table again. It must be
    the enriched frame complete through `for_date`.

    With `forced_slot` (issue #88 part B, amendment substitution/addition)
    the document additionally carries one appended slot whose only
    candidate is the athlete-chosen exercise, resolved through exactly
    the same candidate-fact machinery as every template pool (vetoes,
    injury exclusion, suitability, e1RM basis, stimulus, injury
    regions) — the chosen exercise is included in `all_candidates` even
    when no template pool contains it, so none of its facts are stubs.
    The caller prunes the document to that slot before running the CLI;
    generation exports pass no forced slot and are unchanged.

    With `request_catalogue` (schema v26, issue #137; iOS
    issuance only) the document additionally carries the
    `catalogue` subdocument: all-taxonomy static candidate
    facts plus the all-exercise rows the plan blocks bound to
    their pools, so the core returns the exact load catalogue
    in the same call. Web/preview/what-if exports never set it
    and carry no `catalogue` key.
    """
    accessory_type = minimum_session_mod.ACCESSORY_SESSION_TYPE
    if session_type not in templates.SESSION_TYPES and session_type != accessory_type:
        raise ValueError(
            f"unknown session type {session_type!r}; expected one of "
            f"{templates.SESSION_TYPES + (accessory_type,)}"
        )
    view = store if store is not None else StoreView.from_connection(conn, for_date)
    taxonomy = view.taxonomy.entities if view.taxonomy is not None else {}
    if session_type == accessory_type:
        # Explicit accessory-only/minimum (schema v30, issue #157
        # B1): the whole synthetic cross-template pool goes to the
        # core, which picks and fills the slots. An amendment
        # load-solve prunes the document to its forced slot.
        template = minimum_session_mod.build_accessory_template(
            body=view.config.session_types, entities=taxonomy,
            collections_document=view.config.collections,
            patterns_document=view.config.patterns,
        )
    else:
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
    previous = view.previous_choices(
        session_type=session_type,
        before_date=for_date,
        slot_ids=tuple(slot.id for slot in template.slots),
    )

    rir_windows = _rir_windows(view, all_candidates)
    history = _history_document(
        conn,
        view,
        taxonomy=taxonomy,
        thresholds=thresholds,
        exercise_ids=all_candidates,
        rir_windows=rir_windows,
        for_date=for_date,
        history_frame=history_frame,
    )
    # Load-reduction facts (schema v7, issue #96 PR A): injury
    # ceiling per candidate from the resolved signal + YAML link
    # table (the core skips the back-flare region, because MOD-BACK-001
    # owns it), and per-lift component scores from the bounded history
    # frame with the profile VBT calibration — the same calibration
    # the flag-off injury stage builds. One grouped pass for every
    # pool candidate; the core derives adjustment/trigger/factor.
    # Link table from the bundle; profile-resolved ceiling values and
    # structural injury policy (flare boundary, back-flare region)
    # reach the Rust core. Flag-off deliberately keeps the YAML
    # boundary and low_back semantics (issue #98 PR 2).
    injury_config = _resolved_injury_config(view)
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
    spinal_rule = generator._spinal_rule(view.config.rule_document)
    spinal_costs, spinal_excluded_patterns = _spinal_policy(view)

    profile = view.athlete_profile(as_of=for_date) or {}
    undulation_config = _undulation_config(view)
    calendar = _calendar_facts(
        view, for_date=for_date, profile=profile, thresholds=thresholds
    )
    volume_doc = _volume_document(
        conn,
        view,
        for_date=for_date,
        taxonomy=taxonomy,
        spinal_costs=spinal_costs,
        spinal_excluded_patterns=spinal_excluded_patterns,
    )
    under_mev_doc = _under_mev_supplied(view)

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
                        stimulus_rating=stimulus_ratings.get(exercise_id),
                        spinal_costs=spinal_costs,
                        spinal_excluded_patterns=spinal_excluded_patterns,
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
                stimulus_rating=stimulus_ratings.get(forced_slot.exercise_id),
                spinal_costs=spinal_costs,
                spinal_excluded_patterns=spinal_excluded_patterns,
                rir_window=rir_windows.get(forced_slot.exercise_id),
            )
        )

    required_minutes = int(view.required_target())
    session_fit = _session_fit_facts(
        view,
        settings=settings,
        thresholds=thresholds,
        required_minutes=required_minutes,
    )
    accessory_facts = None
    if session_type == accessory_type and forced_slot is None:
        target = minimum_session_mod.explicit_accessory_target(
            requested=accessory_target_minutes,
            required_minutes=required_minutes,
        )
        if target <= 0:
            raise ValueError("target_minutes must be positive")
        accessory_facts = _accessory_shape_facts(
            view, template, taxonomy, for_date=for_date,
            window_days=session_fit["config"]["pattern_history_days"],
        )
        # The requested target, stated typed (schema v24): it may be
        # the profile maximum rather than a YAML minimum target, which
        # is exactly what `accessories_only` licenses in the core.
        # stated typed (schema v24): it may be the profile
        # maximum rather than a YAML minimum target, which is
        # exactly what `accessories_only` licenses in the core.
        session_fit["minimum"].update(
            {
                "requested": True,
                "target_minutes": int(target),
                "include_main": False,
                "accessories_only": True,
            }
        )
    injury_preference_doc = view.config.injury_preference or {}
    injury_enabled = bool(settings.injury_preference_enabled)
    warmup = view.features.warmup

    document = {
        "schema_version": SCHEMA_VERSION,
        "session": {
            "date": for_date,
            "session_type": session_type,
            # YAML-authoritative session-type hinge flags (schema v18,
            # issue #98 PR 1); the core derives session.hinge_day.
            # The synthetic accessory shape is not a configured type
            # and is not a hinge day (the same reading
            # `templates.hinge_day_for` documents flag-off), stated
            # in the typed mapping rather than left for the core to
            # guess from the session-type name.
            "hinge_day_by_type": {
                **templates.hinge_day_by_session_type(view.config.session_types),
                **(
                    {minimum_session_mod.ACCESSORY_SESSION_TYPE: False}
                    if session_type == minimum_session_mod.ACCESSORY_SESSION_TYPE
                    else {}
                ),
            },
        },
        "calendar": calendar,
        "accessory_shape": accessory_facts,
        "slots": slots,
        "choose_one_groups": [
            {"id": group, "slot_ids": list(alternatives)}
            for group, alternatives in template.choose_one
        ],
        "constraints": {
            # An explicit accessory-only session has no main-lift
            # coverage contract: required patterns are empty, and
            # the core rejects a document that states otherwise
            # for the typed shape (schema v24).
            "required_patterns": (
                []
                if session_type == minimum_session_mod.ACCESSORY_SESSION_TYPE
                else list(
                    generator._required_pattern_keys(policy, session_type, registry)
                )
            ),
            # Spinal spent and volume target/done/band are core-derived
            # from the volume block (schema v22); only the cap, band
            # factors, managed group order and tolerance travel.
            "spinal": {
                "cap": float(view.features.spinal_cap),
                "set_factors": [dict(b) for b in view.features.spinal_set_factors],
                "intensity_factors": [
                    dict(b) for b in view.features.spinal_intensity_factors
                ],
            },
            "volume": {
                "groups": [
                    {"group": str(group)}
                    for group in view.features.volume.managed_keys
                ],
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
        # Flare (schema v19) and the continuity calibration
        # (schema v21) are both core-derived; no modifier fact
        # travels on the wire.
        "modifiers": {},
        "history": history,
        "volume": volume_doc,
        "undulation": undulation_config,
        "under_mev": under_mev_doc,
        "safety": _safety_document(
            conn,
            for_date=for_date,
            settings_defaults=view.config.settings_defaults,
            injury_config=injury_config,
            registry=registry,
            thresholds=thresholds,
            candidates=all_candidates,
            taxonomy=taxonomy,
            deload_lookback_days=int(view.features.deload.local_lookback_days),
        ),
        "session_fit": session_fit,
        "trims": _trim_supplied(
            view,
            profile=profile,
            spinal_rule=spinal_rule,
        ),
        "deload": _deload_document(
            conn,
            view,
            for_date=for_date,
            profile=profile,
            context=deload_context or deload_feature.NO_DELOAD,
        ),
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
                **{
                    f"continuity_{key}": value
                    for key, value in _continuity_tiers_document(thresholds).items()
                },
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
    if request_catalogue:
        document["catalogue"] = _catalogue_document(
            conn,
            view,
            taxonomy=taxonomy,
            registry=registry,
            tax_config=tax_config,
            demand_catalogue=demand_catalogue,
            thresholds=thresholds,
            role_quality_config=role_quality_config,
            spinal_costs=spinal_costs,
            spinal_excluded_patterns=spinal_excluded_patterns,
            injury_config=injury_config,
            for_date=for_date,
            history_frame=history_frame,
        )
    return document


def _catalogue_document(
    conn: sqlite3.Connection,
    view: StoreView,
    *,
    taxonomy: Mapping[str, Any],
    registry: Any,
    tax_config: selection_tax.TaxConfig,
    demand_catalogue: demands_feature.DemandCatalogue,
    thresholds: Thresholds,
    role_quality_config: Any,
    spinal_costs: Mapping[str, float],
    spinal_excluded_patterns: Any,
    injury_config: Any,
    for_date: str,
    history_frame: Any | None = None,
) -> dict[str, Any]:
    """The catalogue request subdocument (schema v26, issue #137).

    Only what the plan document bounds to its pools is added,
    widened to the whole taxonomy through the same builders and
    bounds the plan blocks use: static candidate facts per
    exercise (`_candidate`), equivalents/e1RM-applicability and
    override/withdrawal rows (`_history_document` bounded to
    the taxonomy), and latest suitability plus matching
    constraint rows (`_safety_document` bounded likewise).
    Working-set history is not duplicated: the core reuses
    `history.continuity_sets` and the plan's VBT calibration.
    The plan blocks themselves are untouched, so requesting a
    catalogue cannot move the plan.
    """
    exercise_ids = sorted(taxonomy)
    rir_windows = _rir_windows(view, exercise_ids)
    history = _history_document(
        conn,
        view,
        taxonomy=taxonomy,
        thresholds=thresholds,
        exercise_ids=exercise_ids,
        rir_windows=rir_windows,
        for_date=for_date,
        history_frame=history_frame,
    )
    safety = _safety_document(
        conn,
        for_date=for_date,
        settings_defaults=view.config.settings_defaults,
        injury_config=injury_config,
        registry=registry,
        thresholds=thresholds,
        candidates=exercise_ids,
        taxonomy=taxonomy,
        deload_lookback_days=int(view.features.deload.local_lookback_days),
    )
    return {
        "exercises": [
            _candidate(
                exercise_id,
                view=view,
                registry=registry,
                tax_config=tax_config,
                demand_catalogue=demand_catalogue,
                thresholds=thresholds,
                stimulus_rating=role_quality.stimulus_rating(
                    exercise_id,
                    entities=taxonomy,
                    demands=demand_catalogue,
                    config=role_quality_config,
                ),
                spinal_costs=spinal_costs,
                spinal_excluded_patterns=spinal_excluded_patterns,
                rir_window=rir_windows.get(exercise_id),
            )
            for exercise_id in exercise_ids
        ],
        "equivalents": history["equivalents"],
        "e1rm_applicable": history["e1rm_applicable"],
        "overrides": history["overrides"],
        "withdrawals": history["withdrawals"],
        "suitability_rows": safety["suitability_rows"],
        "constraint_rows": safety["constraint_rows"],
        "quality_stop": registry.quality_stop_default,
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
        "--session-type", required=True,
        choices=templates.SESSION_TYPES
        + (minimum_session_mod.ACCESSORY_SESSION_TYPE,),
    )
    parser.add_argument(
        "--minimum-target-minutes", type=int, default=None,
        help="accessory-only fill target (default: YAML minimum-session default)",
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
            accessory_target_minutes=args.minimum_target_minutes,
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

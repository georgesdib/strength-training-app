//! Deload trigger and scope derivation (schema v23, issue #98 PR 5).
//!
//! Methodology: a scheduled deload is a calendar policy (a block of
//! configured weeks ending in a seven-day window, anchored on the
//! declared block start, re-anchored by declared breaks and owner
//! postponements); a reactive deload is a safety response to measured
//! evidence (consecutive ISO weeks over the spinal cap, or consecutive
//! flaring exposures of one region). The two are different kinds of
//! claim, so they compose differently: an accepted scheduled event is
//! the owner's choice and applies full; an automatic trigger never
//! applies full, it reduces only the scope its evidence names; an
//! unanswered scheduled event is a suggestion beside whatever
//! automatic scope is already in force, never a silent replacement.
//! Spinal evidence pre-empts local evidence because the spinal scope
//! already covers the lifts composing the weekly cost. Multiple
//! qualifying regions union into one local decision so the arithmetic
//! applies once.
//!
//! Ownership: the adapter supplies bounded raw facts (schedule and
//! ledger rows, symptom rows with attribution, continuity sets, the
//! taxonomy projection) and the full resolved policy; this module
//! derives the due event, the acceptance overlay, deferral
//! presentability, both reactive triggers, precedence and scope.
//!
//! Two documents reach the one derivation. A prescription document
//! carries the deload facts inside the full session document and
//! `prepare` derives them in place. A read-only surface that will
//! not issue a session supplies [`DeloadDocument`] instead: only
//! the raw rows and resolved policy this derivation reads, bounded
//! by the adapter to the rows that can move the outcome (issue
//! #126 item 1). The narrow document is not a second derivation —
//! both paths assemble the same internal facts and run the same
//! code, so a standing-state answer cannot drift from the answer
//! a prescription build would derive from the same rows.
//! It returns structured facts only — trigger, scope, evidence,
//! arithmetic inputs — and no human copy. Ledger writes, issuance
//! storage and all wording stay adapter-side. A reactive evaluation
//! that cannot be completed (working sets in the judged window that
//! cannot be costed) is a structured failed diagnostic, never a
//! silent negative: the prescription may still build, with the
//! failure named. Malformed policy or raw rows are rejected.
//!
//! References: `docs/technical/reference/RUST-INPUT-OWNERSHIP.md`
//! (field ownership), `docs/technical/methodology/RESOLVER-ALGORITHM.md`
//! (selection principles), DEC-PROGRAMME-14/15/16 (deload semantics).

use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};

use crate::dates::Date;
use crate::input::{
    BandFactor, DeloadInput, DeloadPresentation, DeloadScope, DeloadScopeSource, ExerciseLink,
    LoadWeights, LocalDeloadScope, OwnerDecision, ResolverInput, MAX_FLARE_LEVEL,
    SUPPORTED_SCHEMA_VERSION,
};
use crate::ResolveError;

fn invalid(message: impl Into<String>) -> ResolveError {
    ResolveError::InvalidInput {
        message: message.into(),
    }
}

/// Which trigger produced an applied decision.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum DeloadTrigger {
    /// Owner-accepted (or CLI-confirmed) scheduled event; full scope.
    Scheduled,
    /// Consecutive weeks over the spinal cap; spinal-cost scope.
    Reactive,
    /// Consecutive flaring regional exposures; local scope.
    ReactiveLocal,
}

impl DeloadTrigger {
    /// Wire name.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Scheduled => "scheduled",
            Self::Reactive => "reactive",
            Self::ReactiveLocal => "reactive_local",
        }
    }
}

/// One usable attributed lift that narrowed a local scope.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AttributionRow {
    pub exercise_id: String,
    pub label: String,
    pub confidence: String,
    pub exposure_on: String,
    pub region: String,
}

/// One machine-readable reason an attribution did not narrow a scope.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AttributionNote {
    pub exposure_on: String,
    /// `attribution_scope_disabled`, `stale_evidence`,
    /// `session_only`, `low_confidence` or `not_in_region_map`.
    pub reason: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub confidence: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub exercise_id: Option<String>,
}

/// Structured evidence behind one applied/suggested outcome. The
/// adapter composes the human reason from these facts; the core
/// never returns wording.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum DeloadEvidence {
    Scheduled(ScheduledEvidence),
    Spinal(SpinalEvidence),
    Local(LocalEvidence),
}

/// Scheduled-event evidence: identity, window and owner state.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScheduledEvidence {
    pub event_id: String,
    pub schedule_anchor: String,
    pub window_starts_on: String,
    pub window_ends_on: String,
    pub block_week: Option<u32>,
    pub every_weeks: u32,
    pub postponed_until: Option<String>,
    /// The postponed window has been reached, so the reason names
    /// the postponement rather than the block week.
    pub postponed_window_reached: bool,
    /// Presented from a pending deferral, not a due window.
    pub deferred_pending: bool,
    pub owner_decision: Option<OwnerDecision>,
    pub owner_decision_id: Option<u64>,
    pub owner_decided_on: Option<String>,
    pub owner_reconsider_after: Option<String>,
}

/// Spinal-trigger evidence: the judged weeks and their costs.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SpinalEvidence {
    pub required_weeks: u32,
    pub available_weeks: u32,
    /// Selected ISO week labels, ascending.
    pub weeks: Vec<String>,
    /// Day gaps between selected week starts.
    pub gaps_days: Vec<i64>,
    pub cap: f64,
    /// Rounded weekly costs for the selected weeks.
    pub costs: BTreeMap<String, f64>,
    /// High-fatigue spinal exercises: the decision scope.
    pub exercise_ids: Vec<String>,
}

/// Local-trigger evidence: one row per qualifying region, in
/// configured region order.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LocalEvidence {
    pub regions: Vec<LocalRegionEvidence>,
}

/// One qualifying region's evidence.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LocalRegionEvidence {
    pub region: String,
    pub label: String,
    /// Qualifying flaring exposures, newest first.
    pub exposures: Vec<ExposureEvidence>,
    pub latest: LatestReading,
    pub exercise_ids: Vec<String>,
    pub patterns: Vec<String>,
    pub scope_source: DeloadScopeSource,
    pub attribution: Vec<AttributionRow>,
    pub attribution_notes: Vec<AttributionNote>,
    /// Latest reading older than the region's entry-age bound:
    /// the deload stays (missing is not recovery) and is flagged.
    pub stale: bool,
}

/// One flaring exposure in a qualifying run.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExposureEvidence {
    pub exposure_on: String,
    pub level: u8,
    pub observed_on: String,
    pub timing: String,
}

/// The region's latest reading at or before the session.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LatestReading {
    pub level: u8,
    pub on: String,
    pub timing: String,
    pub age_days: u32,
}

/// The derived applied decision: trigger, scope and evidence.
/// Scope is explicit so the arithmetic never applies a full
/// deload and undoes it.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeloadDecisionFacts {
    pub trigger: DeloadTrigger,
    pub block_week: Option<u32>,
    pub scope: DeloadScope,
    pub scope_source: DeloadScopeSource,
    pub attribution: Vec<AttributionRow>,
    pub regions: Vec<String>,
    pub patterns: Vec<String>,
    /// Exercises in scope for `local`/`spinal_cost`; empty for
    /// `full` (every item, gated by `include_essential`).
    pub exercise_ids: Vec<String>,
    pub evidence: DeloadEvidence,
    /// Policy reference naming the trigger rule (`reactive.spinal.v1`,
    /// `reactive.local.v1`; empty for scheduled).
    pub policy: String,
    pub event_id: Option<String>,
    pub schedule_anchor: Option<String>,
    pub window_starts_on: Option<String>,
    pub window_ends_on: Option<String>,
    pub owner_decision: Option<OwnerDecision>,
    pub owner_decision_id: Option<u64>,
    pub owner_decided_on: Option<String>,
    pub owner_reconsider_after: Option<String>,
}

impl DeloadDecisionFacts {
    /// Whether this decision may change one exercise's item.
    #[must_use]
    pub fn applies_to(&self, exercise_id: &str) -> bool {
        self.scope == DeloadScope::Full || self.exercise_ids.iter().any(|id| id == exercise_id)
    }
}

/// A presentable scheduled event that is not applied: recorded
/// suggestion-only, changing no set, load or RIR.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeloadSuggestionFacts {
    pub trigger: DeloadTrigger,
    pub block_week: Option<u32>,
    /// Always false: recorded, not applied.
    pub applied: bool,
    pub evidence: DeloadEvidence,
    pub event_id: Option<String>,
    pub schedule_anchor: Option<String>,
    pub window_starts_on: Option<String>,
    pub window_ends_on: Option<String>,
    pub owner_decision: Option<OwnerDecision>,
    pub owner_decision_id: Option<u64>,
    pub owner_decided_on: Option<String>,
    pub owner_reconsider_after: Option<String>,
}

/// One structured trigger-evaluation failure. The adapter
/// composes the error copy from `error_code` and the named
/// exercises; the failure is non-blocking and never reads as
/// "no deload".
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeloadFailure {
    /// `spinal_overload` or `local_deload`.
    pub trigger: String,
    /// `spinal_cost_unavailable` or `local_config_unavailable`.
    pub error_code: String,
    pub exercise_ids: Vec<String>,
    pub detail: Option<String>,
}

/// Spinal evaluation outcome, activated or not.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SpinalEvaluation {
    /// `activated`, `not_activated` or `failed`.
    pub status: String,
    pub trigger: String,
    pub required_weeks: u32,
    pub available_weeks: u32,
    pub weeks: Vec<String>,
    pub gaps_days: Vec<i64>,
    pub cap: f64,
    pub costs: BTreeMap<String, f64>,
    pub exercise_ids: Vec<String>,
    pub error_code: Option<String>,
    pub failure_exercise_ids: Vec<String>,
}

/// Local evaluation outcome.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LocalEvaluation {
    /// `disabled`, `activated`, `not_activated`,
    /// `not_evaluated` (spinal pre-empted) or `failed`.
    pub status: String,
    pub regions: Vec<String>,
    /// Configured scope mode (`attributed`/`mapped`).
    pub scope: String,
    pub attribution_notes: Vec<AttributionNote>,
    pub failures: Vec<DeloadFailure>,
}

/// The regional deloads that qualify on the date, whichever
/// decision is in force. An accepted scheduled event or the spinal
/// trigger takes precedence over the local decision, so `applied`
/// alone cannot tell a standing-state surface that a region is
/// still flaring. Evidence only: nothing here changes a session.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LocalStanding {
    /// One row per qualifying region, in configured region order.
    pub regions: Vec<LocalRegionEvidence>,
    /// The regional evaluation itself; unlike
    /// `DeloadEvaluation::local` it is never `not_evaluated`
    /// because another trigger took precedence.
    pub evaluation: LocalEvaluation,
}

/// Scheduled evaluation outcome.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScheduledEvaluation {
    /// `due`, `deferred_pending`, `not_due`, `disabled`,
    /// `no_anchor` or `suppressed_break`.
    pub status: String,
    pub event_id: Option<String>,
    pub schedule_anchor: Option<String>,
    pub window_starts_on: Option<String>,
    pub window_ends_on: Option<String>,
    pub block_week: Option<u32>,
    pub owner_decision: Option<OwnerDecision>,
}

/// The structured reactive/scheduled evaluation diagnostic.
/// `status` follows the reactive evaluation (`disabled`,
/// `not_evaluated`, `activated`, `not_activated`, `failed`);
/// the local and scheduled halves state their own outcomes.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeloadEvaluation {
    pub status: String,
    /// `spinal_overload` when the spinal trigger activated.
    pub trigger: Option<String>,
    pub failures: Vec<DeloadFailure>,
    pub spinal: Option<SpinalEvaluation>,
    pub local: Option<LocalEvaluation>,
    pub scheduled: Option<ScheduledEvaluation>,
}

/// Everything `prepare` derives for the deload stage.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DerivedDeload {
    pub applied: Option<DeloadDecisionFacts>,
    pub suggestion: Option<DeloadSuggestionFacts>,
    /// The due (or deferred-pending) scheduled event, whether or
    /// not this presentation applies or suggests it. Read-only
    /// surfaces report the standing event and owner decision from
    /// these facts; `applied`/`suggestion` alone cannot distinguish
    /// a dismissed or deferred event from no event at all.
    pub scheduled: Option<DeloadSuggestionFacts>,
    pub evaluation: DeloadEvaluation,
    /// Standing regional state for read-only surfaces.
    pub local_standing: LocalStanding,
}

/// One raw symptom row as the deload derivation reads it: the
/// declared date, timing, level and attribution. The recorded-on
/// date a prescription document carries for known-as-of safety
/// state is not read here and does not travel.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeloadSymptomRow {
    pub log_id: u64,
    pub region: String,
    pub logged_on: String,
    pub timing: String,
    pub level: u8,
    pub attributed_session_id: Option<String>,
    pub attributed_exercise_id: Option<String>,
    pub attribution_confidence: Option<String>,
}

/// One injury region's deload policy: enablement, attribution
/// narrowing, exposure threshold, staleness bound and the direct/
/// indirect link clauses. Signal enablement and irritant clauses
/// judge other stages and do not travel.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeloadRegionPolicy {
    pub region: String,
    pub label: String,
    pub deload_enabled: bool,
    pub attribution_scope_enabled: bool,
    pub min_session_load: u32,
    pub max_entry_age_days: u32,
    pub direct: ExerciseLink,
    pub indirect: ExerciseLink,
}

/// One working set as the reactive triggers read it. Only working
/// sets travel, so there is no working flag to misread; load
/// basis, data-quality flags and velocity judge other stages and
/// do not travel. `load_kg`/`reps`/`rir` absent is unknown, never
/// zero.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeloadSet {
    pub session_id: String,
    pub exercise_id: String,
    pub date: String,
    pub load_kg: Option<f64>,
    pub reps: Option<f64>,
    pub rir: Option<f64>,
}

/// One taxonomy exercise as the deload derivation reads it: label
/// for attribution evidence, pattern/muscles/flags for region link
/// matching, and the spinal classification. The volume-target key
/// judges volume derivations and does not travel.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeloadProjection {
    pub label: String,
    pub pattern: Option<String>,
    pub primary_muscles: Vec<String>,
    pub taxonomy_flags: Vec<String>,
    pub high_fatigue_spinal: bool,
    pub spinal_cost: Option<f64>,
}

/// Spinal policy the reactive spinal trigger judges from: the cap
/// and band factors, per-exercise base-cost overrides and the
/// patterns whose work never counts. All supplied, none defaulted.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeloadSpinalFacts {
    pub cap: f64,
    pub set_factors: Vec<BandFactor>,
    pub intensity_factors: Vec<BandFactor>,
    pub costs: BTreeMap<String, f64>,
    pub excluded_patterns: Vec<String>,
}

/// The narrow deload-only input document (issue #126 item 1).
///
/// A read-only surface supplies exactly the raw rows and resolved
/// policy the derivation reads — no candidate pools, no session
/// template, no other derivation's history lists. Bounds the
/// adapter states and this module relies on:
///
/// * `symptom_rows`: deload-enabled regions only; every row in the
///   local lookback window through the day after `date` (the
///   next-morning exposure reading), plus the latest row at or
///   before `date` per region (the standing latest reading,
///   however old);
/// * `working_sets`: working sets at or before `date` that can
///   move a trigger — every set of a high-fatigue-spinal or
///   unprojected exercise (the spinal trigger's costed weeks and
///   uncostable evidence span the whole history, so this bound is
///   by exercise relevance, not by date), plus region-linked sets
///   inside the local lookback window;
/// * `exercise_projection`: every high-fatigue or region-linked
///   taxonomy exercise (the spinal/local scopes name them whether
///   or not they were performed) and every exercise appearing in
///   `working_sets` (an unprojected performed exercise is
///   uncostable evidence, so absence must mean exactly that);
/// * `deload`: the same config/policy/schedule block a
///   prescription document carries, with the same row bounds.
///
/// `schema_version` is the one document schema version: the narrow
/// document changes shape only when that version moves, so a shell
/// built for another version is rejected, never guessed at.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DeloadDocument {
    pub schema_version: u32,
    /// ISO date the standing state is judged at, `YYYY-MM-DD`.
    pub date: String,
    /// Declared block anchor, if any; the scheduled occurrence
    /// anchors on it and there is no anchor-free schedule.
    pub block_start_date: Option<String>,
    pub deload: DeloadInput,
    pub symptom_rows: Vec<DeloadSymptomRow>,
    /// Every configured region in configured order, deload-enabled
    /// or not: policy is stated whole and validated whole.
    pub injury_regions: Vec<DeloadRegionPolicy>,
    pub load_weights: LoadWeights,
    pub working_sets: Vec<DeloadSet>,
    /// Whether an e1RM is meaningful per exercise in
    /// `working_sets`; absent is not applicable, fail closed.
    pub e1rm_applicable: BTreeMap<String, bool>,
    /// Highest reps a set e1RM estimate accepts at all; beyond it
    /// the set's intensity is unknown and poisons its exposure
    /// group rather than reading as light.
    pub e1rm_max_usable_reps: u32,
    pub exercise_projection: BTreeMap<String, DeloadProjection>,
    pub spinal: DeloadSpinalFacts,
}

/// The facts the one derivation reads, borrowed from whichever
/// document supplied them.
struct Facts<'a> {
    date: &'a str,
    block_start_date: Option<&'a str>,
    deload: &'a DeloadInput,
    symptom_rows: &'a [DeloadSymptomRow],
    injury_regions: &'a [DeloadRegionPolicy],
    load_weights: LoadWeights,
    working_sets: &'a [DeloadSet],
    e1rm_applicable: &'a BTreeMap<String, bool>,
    e1rm_max_usable_reps: u32,
    exercise_projection: &'a BTreeMap<String, DeloadProjection>,
    spinal: &'a DeloadSpinalFacts,
}

impl DeloadDocument {
    fn facts(&self) -> Facts<'_> {
        Facts {
            date: &self.date,
            block_start_date: self.block_start_date.as_deref(),
            deload: &self.deload,
            symptom_rows: &self.symptom_rows,
            injury_regions: &self.injury_regions,
            load_weights: self.load_weights,
            working_sets: &self.working_sets,
            e1rm_applicable: &self.e1rm_applicable,
            e1rm_max_usable_reps: self.e1rm_max_usable_reps,
            exercise_projection: &self.exercise_projection,
            spinal: &self.spinal,
        }
    }
}

/// The deload facts of a full session document, converted to the
/// narrow shapes. The prescription path derives through this so
/// both documents run identical code over identical facts; the
/// conversion only drops fields the derivation never reads and
/// non-working sets it always skipped.
struct OwnedFacts {
    symptom_rows: Vec<DeloadSymptomRow>,
    injury_regions: Vec<DeloadRegionPolicy>,
    working_sets: Vec<DeloadSet>,
    exercise_projection: BTreeMap<String, DeloadProjection>,
    spinal: DeloadSpinalFacts,
}

impl OwnedFacts {
    fn from_full(input: &ResolverInput) -> Self {
        Self {
            symptom_rows: input
                .safety
                .symptom_rows
                .iter()
                .map(|row| DeloadSymptomRow {
                    log_id: row.log_id,
                    region: row.region.clone(),
                    logged_on: row.logged_on.clone(),
                    timing: row.timing.clone(),
                    level: row.level,
                    attributed_session_id: row.attributed_session_id.clone(),
                    attributed_exercise_id: row.attributed_exercise_id.clone(),
                    attribution_confidence: row.attribution_confidence.clone(),
                })
                .collect(),
            injury_regions: input
                .safety
                .injury_regions
                .iter()
                .map(|region| DeloadRegionPolicy {
                    region: region.region.clone(),
                    label: region.label.clone(),
                    deload_enabled: region.deload_enabled,
                    attribution_scope_enabled: region.attribution_scope_enabled,
                    min_session_load: region.min_session_load,
                    max_entry_age_days: region.max_entry_age_days,
                    direct: region.direct.clone(),
                    indirect: region.indirect.clone(),
                })
                .collect(),
            working_sets: input
                .history
                .continuity_sets
                .iter()
                .filter(|set| set.is_working_set)
                .map(|set| DeloadSet {
                    session_id: set.session_id.clone(),
                    exercise_id: set.exercise_id.clone(),
                    date: set.date.clone(),
                    load_kg: set.load_kg,
                    reps: set.reps,
                    rir: set.rir,
                })
                .collect(),
            exercise_projection: input
                .volume
                .exercise_projection
                .iter()
                .map(|(id, item)| {
                    (
                        id.clone(),
                        DeloadProjection {
                            label: item.label.clone(),
                            pattern: item.pattern.clone(),
                            primary_muscles: item.primary_muscles.clone(),
                            taxonomy_flags: item.taxonomy_flags.clone(),
                            high_fatigue_spinal: item.high_fatigue_spinal,
                            spinal_cost: item.spinal_cost,
                        },
                    )
                })
                .collect(),
            spinal: DeloadSpinalFacts {
                cap: input.constraints.spinal.cap,
                set_factors: input.constraints.spinal.set_factors.clone(),
                intensity_factors: input.constraints.spinal.intensity_factors.clone(),
                costs: input.volume.policy.spinal.costs.clone(),
                excluded_patterns: input.volume.policy.spinal.excluded_patterns.clone(),
            },
        }
    }

    fn facts<'a>(&'a self, input: &'a ResolverInput) -> Facts<'a> {
        Facts {
            date: &input.session.date,
            block_start_date: input.calendar.block_start_date.as_deref(),
            deload: &input.deload,
            symptom_rows: &self.symptom_rows,
            injury_regions: &self.injury_regions,
            load_weights: input.safety.load_weights,
            working_sets: &self.working_sets,
            e1rm_applicable: &input.history.e1rm_applicable,
            e1rm_max_usable_reps: input.history.e1rm_policy.max_usable_reps,
            exercise_projection: &self.exercise_projection,
            spinal: &self.spinal,
        }
    }
}

fn parse_date(value: &str, where_: &str) -> Result<Date, ResolveError> {
    Date::parse_prefix(value)
        .filter(|_| value.len() == 10)
        .ok_or_else(|| invalid(format!("deload {where_} date {value:?} is not YYYY-MM-DD")))
}

#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
fn validate_policy(input: &Facts) -> Result<(), ResolveError> {
    let policy = &input.deload.policy;
    let config = &input.deload.config;
    if policy.scheduled.every_weeks == 0 {
        return Err(invalid(
            "deload policy scheduled.every_weeks must be at least 1",
        ));
    }
    if policy.reactive.consecutive_weeks == 0 {
        return Err(invalid(
            "deload policy reactive.consecutive_weeks must be at least 1",
        ));
    }
    if policy.reactive.consecutive_flares == 0 {
        return Err(invalid(
            "deload policy reactive.consecutive_flares must be at least 1",
        ));
    }
    if policy.reactive.local.lookback_days == 0 {
        return Err(invalid(
            "deload policy reactive.local.lookback_days must be at least 1",
        ));
    }
    let confidences = &policy.reactive.local.scope_confidences;
    if confidences.is_empty() {
        return Err(invalid(
            "deload policy reactive.local.scope_confidences must be non-empty",
        ));
    }
    let mut seen = BTreeSet::new();
    for confidence in confidences {
        if !seen.insert(*confidence) {
            return Err(invalid(
                "deload policy reactive.local.scope_confidences must be distinct",
            ));
        }
    }
    if config.minimum_sets == 0 {
        return Err(invalid("deload config minimum_sets must be at least 1"));
    }
    if !config.load_multiplier.is_finite()
        || config.load_multiplier <= 0.0
        || config.load_multiplier > 1.0
    {
        return Err(invalid("deload config load_multiplier must be in (0, 1]"));
    }
    let weights = &input.load_weights;
    if weights.direct == 0 || weights.indirect == 0 {
        return Err(invalid(
            "safety load_weights direct/indirect must be positive",
        ));
    }
    let mut region_names = BTreeSet::new();
    for region in input.injury_regions {
        if region.region.is_empty() || !region_names.insert(region.region.as_str()) {
            return Err(invalid(format!(
                "injury region {:?} is empty or duplicated",
                region.region
            )));
        }
        if region.max_entry_age_days == 0 {
            return Err(invalid(format!(
                "safety injury region {:?} max_entry_age_days must be positive",
                region.region
            )));
        }
        if region.min_session_load == 0 {
            return Err(invalid(format!(
                "safety injury region {:?} min_session_load must be positive",
                region.region
            )));
        }
    }
    // Raw schedule/ledger rows are validated even when the
    // presentation derives nothing: malformed facts are rejected,
    // never carried silently.
    let schedule = &input.deload.schedule;
    let mut break_ids = BTreeSet::new();
    for row in &schedule.breaks {
        if !break_ids.insert(row.break_id) {
            return Err(invalid(format!(
                "deload schedule duplicate break_id {}",
                row.break_id
            )));
        }
        let starts = parse_date(&row.starts_on, "break starts_on")?;
        let ends = parse_date(&row.ends_on, "break ends_on")?;
        if ends < starts {
            return Err(invalid(format!(
                "deload schedule break {} ends before it starts",
                row.break_id
            )));
        }
    }
    let mut postponement_ids = BTreeSet::new();
    for row in &schedule.postponements {
        if !postponement_ids.insert(row.postponement_id) {
            return Err(invalid(format!(
                "deload schedule duplicate postponement_id {}",
                row.postponement_id
            )));
        }
        parse_date(&row.recorded_on, "postponement recorded_on")?;
        parse_date(&row.postponed_until, "postponement postponed_until")?;
    }
    let mut decision_ids = BTreeSet::new();
    for row in &schedule.decisions {
        if !decision_ids.insert(row.decision_id) {
            return Err(invalid(format!(
                "deload schedule duplicate decision_id {}",
                row.decision_id
            )));
        }
        if row.event_id.is_empty() {
            return Err(invalid("deload schedule decision event_id is empty"));
        }
        parse_date(&row.schedule_anchor, "decision schedule_anchor")?;
        parse_date(&row.window_starts_on, "decision window_starts_on")?;
        parse_date(&row.window_ends_on, "decision window_ends_on")?;
        parse_date(
            row.decided_at.get(..10).unwrap_or(&row.decided_at),
            "decision decided_at",
        )?;
    }
    if input.e1rm_max_usable_reps == 0 {
        return Err(invalid("e1rm_max_usable_reps must be positive"));
    }
    if !input.spinal.cap.is_finite() {
        return Err(invalid("spinal cap must be finite"));
    }
    for band in input
        .spinal
        .set_factors
        .iter()
        .chain(&input.spinal.intensity_factors)
    {
        if !band.max.is_finite() || !band.factor.is_finite() {
            return Err(invalid("spinal band factors must be finite"));
        }
    }
    for set in input.working_sets {
        parse_date(&set.date, "working set")?;
        for (name, value) in [
            ("load_kg", set.load_kg),
            ("reps", set.reps),
            ("rir", set.rir),
        ] {
            if value.is_some_and(|value| !value.is_finite()) {
                return Err(invalid(format!(
                    "working set {} {} {name} is not finite",
                    set.session_id, set.exercise_id
                )));
            }
        }
    }
    let mut symptom_ids = BTreeSet::new();
    for row in input.symptom_rows {
        if !symptom_ids.insert(row.log_id) {
            return Err(invalid(format!(
                "symptom row log_id {} is duplicated",
                row.log_id
            )));
        }
        if row.level > MAX_FLARE_LEVEL {
            return Err(invalid(format!(
                "symptom row {} level {} is off the symptom scale",
                row.log_id, row.level
            )));
        }
        parse_date(&row.logged_on, "symptom logged_on")?;
        if let Some(confidence) = &row.attribution_confidence {
            if !matches!(confidence.as_str(), "possible" | "likely" | "strong") {
                return Err(invalid(format!(
                    "safety symptom row {} attribution_confidence {confidence:?} \
                     is outside the stored vocabulary",
                    row.log_id
                )));
            }
        }
    }
    Ok(())
}

/// The latest scheduled occurrence at or before the session, due
/// or not, plus why there is none when there is none.
struct Occurrence {
    event_id: String,
    anchor: Date,
    window_start: Date,
    window_end: Date,
    block_week: u32,
    due: bool,
    postponed_until: Option<Date>,
}

enum ScheduleOutcome {
    Occurrence(Occurrence),
    Disabled,
    NoAnchor,
    SuppressedBreak,
    NotDue,
}

fn scheduled_occurrence(input: &Facts, session: Date) -> ScheduleOutcome {
    let policy = &input.deload.policy;
    if !policy.enabled || !policy.scheduled.enabled {
        return ScheduleOutcome::Disabled;
    }
    let Some(anchor_raw) = input.block_start_date else {
        return ScheduleOutcome::NoAnchor;
    };
    let Some(mut anchor) = Date::parse_prefix(anchor_raw) else {
        return ScheduleOutcome::NoAnchor;
    };
    if session < anchor {
        return ScheduleOutcome::NotDue;
    }
    let schedule = &input.deload.schedule;
    let cancelled: BTreeSet<u64> = schedule
        .breaks
        .iter()
        .filter_map(|row| row.cancels_break_id)
        .collect();
    let active: Vec<_> = schedule
        .breaks
        .iter()
        .filter(|row| row.cancels_break_id.is_none() && !cancelled.contains(&row.break_id))
        .collect();
    // A declared break suppresses the deload while active and
    // restarts the clock on its first day back.
    for row in &active {
        let (Some(starts), Some(ends)) = (
            Date::parse_prefix(&row.starts_on),
            Date::parse_prefix(&row.ends_on),
        ) else {
            continue;
        };
        if starts <= session && session <= ends {
            return ScheduleOutcome::SuppressedBreak;
        }
    }
    let mut latest_end: Option<Date> = None;
    for row in &active {
        let Some(end) = Date::parse_prefix(&row.ends_on) else {
            continue;
        };
        if end < anchor || end > session {
            continue;
        }
        if latest_end.is_none_or(|current| end > current) {
            latest_end = Some(end);
        }
    }
    if let Some(end) = latest_end {
        anchor = end.add_days(1);
    }
    // Latest postponement recorded at or before the session; it
    // re-anchors only when recorded after the latest break end.
    let postponed = schedule
        .postponements
        .iter()
        .filter(|row| Date::parse_prefix(&row.recorded_on).is_some_and(|day| day <= session))
        .max_by(|a, b| {
            a.recorded_on
                .cmp(&b.recorded_on)
                .then(a.postponement_id.cmp(&b.postponement_id))
        });
    let mut postponed_until = None;
    if let Some(row) = postponed {
        let recorded = Date::parse_prefix(&row.recorded_on).expect("validated");
        if latest_end.is_none_or(|end| recorded > end) {
            let until = Date::parse_prefix(&row.postponed_until).expect("validated");
            postponed_until = Some(until);
            anchor = until.add_days(-7 * (i64::from(policy.scheduled.every_weeks) - 1));
        }
    }
    let week = session.days_between(anchor) / 7 + 1;
    if week < 1 {
        return ScheduleOutcome::NotDue;
    }
    let every = i64::from(policy.scheduled.every_weeks);
    let occurrence = week / every;
    if occurrence < 1 {
        return ScheduleOutcome::NotDue;
    }
    let window_start = anchor.add_days(7 * (occurrence * every - 1));
    let window_end = window_start.add_days(6);
    ScheduleOutcome::Occurrence(Occurrence {
        event_id: format!("scheduled:{}:{}", anchor.iso(), window_start.iso()),
        anchor,
        window_start,
        window_end,
        block_week: u32::try_from(occurrence * every).unwrap_or(u32::MAX),
        due: window_start <= session && session <= window_end,
        postponed_until,
    })
}

/// A scheduled event with its standing owner answer: the due
/// occurrence, or a pending deferral presented again.
struct ScheduledEvent {
    evidence: ScheduledEvidence,
    block_week: Option<u32>,
}

#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
fn scheduled_event(
    input: &Facts,
    session: Date,
    include_deferred: bool,
) -> (Option<ScheduledEvent>, ScheduledEvaluation) {
    let policy = &input.deload.policy;
    let schedule = &input.deload.schedule;
    let outcome = scheduled_occurrence(input, session);
    let (latest, status) = match &outcome {
        ScheduleOutcome::Occurrence(occurrence) => (
            Some(occurrence),
            if occurrence.due { "due" } else { "not_due" },
        ),
        ScheduleOutcome::Disabled => (None, "disabled"),
        ScheduleOutcome::NoAnchor => (None, "no_anchor"),
        ScheduleOutcome::SuppressedBreak => (None, "suppressed_break"),
        ScheduleOutcome::NotDue => (None, "not_due"),
    };
    let evaluation = |status: &str,
                      event_id: Option<String>,
                      anchor: Option<String>,
                      starts: Option<String>,
                      ends: Option<String>,
                      block_week: Option<u32>,
                      owner: Option<OwnerDecision>| ScheduledEvaluation {
        status: status.to_string(),
        event_id,
        schedule_anchor: anchor,
        window_starts_on: starts,
        window_ends_on: ends,
        block_week,
        owner_decision: owner,
    };
    // A deferral on an older block is retired once the schedule
    // has produced a newer one: only a pending deferral whose
    // window starts at or after the latest occurrence's window
    // is presentable.
    let pending_deferral = if include_deferred {
        latest.and_then(|occurrence| {
            schedule
                .decisions
                .iter()
                .filter(|row| {
                    row.decision == OwnerDecision::Deferred
                        && row.window_starts_on >= occurrence.window_start.iso()
                        && !schedule.decisions.iter().any(|later| {
                            later.event_id == row.event_id && later.decision_id > row.decision_id
                        })
                })
                .max_by_key(|row| row.decision_id)
        })
    } else {
        None
    };
    let due = latest.filter(|occurrence| occurrence.due);
    if let (Some(row), None) = (pending_deferral, due) {
        let evidence = ScheduledEvidence {
            event_id: row.event_id.clone(),
            schedule_anchor: row.schedule_anchor.clone(),
            window_starts_on: row.window_starts_on.clone(),
            window_ends_on: row.window_ends_on.clone(),
            block_week: None,
            every_weeks: policy.scheduled.every_weeks,
            postponed_until: None,
            postponed_window_reached: false,
            deferred_pending: true,
            owner_decision: Some(row.decision),
            owner_decision_id: Some(row.decision_id),
            owner_decided_on: Some(row.decided_at[..10].to_string()),
            owner_reconsider_after: row.reconsider_after_issuance_id.clone(),
        };
        let mut event = ScheduledEvent {
            evidence,
            block_week: None,
        };
        apply_pending_overlay(input, &mut event);
        let eval = evaluation(
            "deferred_pending",
            Some(event.evidence.event_id.clone()),
            Some(event.evidence.schedule_anchor.clone()),
            Some(event.evidence.window_starts_on.clone()),
            Some(event.evidence.window_ends_on.clone()),
            None,
            event.evidence.owner_decision,
        );
        return (Some(event), eval);
    }
    let Some(occurrence) = due else {
        let eval = match latest {
            Some(occurrence) => evaluation(
                status,
                Some(occurrence.event_id.clone()),
                Some(occurrence.anchor.iso()),
                Some(occurrence.window_start.iso()),
                Some(occurrence.window_end.iso()),
                Some(occurrence.block_week),
                None,
            ),
            None => evaluation(status, None, None, None, None, None, None),
        };
        return (None, eval);
    };
    let stored = schedule
        .decisions
        .iter()
        .filter(|row| row.event_id == occurrence.event_id)
        .max_by_key(|row| row.decision_id);
    let evidence = ScheduledEvidence {
        event_id: occurrence.event_id.clone(),
        schedule_anchor: occurrence.anchor.iso(),
        window_starts_on: occurrence.window_start.iso(),
        window_ends_on: occurrence.window_end.iso(),
        block_week: Some(occurrence.block_week),
        every_weeks: policy.scheduled.every_weeks,
        postponed_until: occurrence.postponed_until.map(Date::iso),
        postponed_window_reached: occurrence
            .postponed_until
            .is_some_and(|until| session >= until),
        deferred_pending: false,
        owner_decision: stored.map(|row| row.decision),
        owner_decision_id: stored.map(|row| row.decision_id),
        owner_decided_on: stored.map(|row| row.decided_at[..10].to_string()),
        owner_reconsider_after: stored.and_then(|row| row.reconsider_after_issuance_id.clone()),
    };
    let mut event = ScheduledEvent {
        evidence,
        block_week: Some(occurrence.block_week),
    };
    apply_pending_overlay(input, &mut event);
    let eval = evaluation(
        "due",
        Some(event.evidence.event_id.clone()),
        Some(event.evidence.schedule_anchor.clone()),
        Some(event.evidence.window_starts_on.clone()),
        Some(event.evidence.window_ends_on.clone()),
        event.block_week,
        event.evidence.owner_decision,
    );
    (Some(event), eval)
}

fn apply_pending_overlay(input: &Facts, event: &mut ScheduledEvent) {
    let schedule = &input.deload.schedule;
    if let (Some(decision), Some(event_id)) = (
        schedule.pending_owner_decision,
        schedule.pending_event_id.as_deref(),
    ) {
        if event_id == event.evidence.event_id {
            event.evidence.owner_decision = Some(decision);
            // The ledger write lands after the build. This is a
            // pending answer, not the identity of an earlier row.
            event.evidence.owner_decision_id = None;
            event.evidence.owner_decided_on = None;
            event.evidence.owner_reconsider_after = None;
        }
    }
}

/// Whether a deferred event must be presented again, decided by
/// issuance, not by a clock. A deferral covers exactly the
/// issuance that recorded it; every later issuance asks again.
/// An unissued deferral is spent by the next issuance rather
/// than asking again immediately.
fn deferral_reconsiderable(event: &ScheduledEvent, issuance_id: Option<&str>) -> bool {
    if event.evidence.owner_decision != Some(OwnerDecision::Deferred) {
        return false;
    }
    let Some(issuance) = issuance_id else {
        return false;
    };
    match event.evidence.owner_reconsider_after.as_deref() {
        Some("unissued") => false,
        Some(covered) => issuance != covered,
        None => true,
    }
}

fn block_week(input: &Facts, session: Date) -> Option<u32> {
    let anchor = Date::parse_prefix(input.block_start_date?)?;
    if session < anchor {
        return None;
    }
    u32::try_from(session.days_between(anchor) / 7 + 1).ok()
}

/// Spinal exposure group state: (sets, intensity sum, intensity
/// count, poisoned by an unknowable ratio).
type SpinalGroupState = (u32, f64, u32, bool);

fn band_factor(value: Option<f64>, bands: &[crate::input::BandFactor]) -> f64 {
    let Some(value) = value else {
        return 1.0;
    };
    for band in bands {
        if value <= band.max {
            return band.factor;
        }
    }
    1.0
}

/// Weekly spinal costs from continuity sets at or before the
/// session, grouped by (ISO week, session, exercise) with the
/// same exposure arithmetic as the spinal spent derivation:
/// base cost (policy override first, taxonomy second) x
/// set-count band x intensity band, intensity the mean
/// load/e1RM over sets carrying both (a missing ratio poisons
/// the mean to unknown; a recorded zero load is excluded and
/// does not poison). Weeks with no costed exposure do not
/// appear. Working sets in the judged window that cannot be
/// costed — no taxonomy projection, or high-fatigue work with
/// no base cost — make the evaluation fail rather than read
/// as zero cost.
#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
fn spinal_evaluation(input: &Facts, session: Date) -> SpinalEvaluation {
    let required = input.deload.policy.reactive.consecutive_weeks;
    let spinal = input.spinal;
    // (week label, monday, session, exercise) -> group state.
    let mut groups: BTreeMap<(String, Date, &str, &str), SpinalGroupState> = BTreeMap::new();
    for set in input.working_sets {
        let Some(day) = Date::parse_prefix(&set.date) else {
            continue;
        };
        if day > session {
            continue;
        }
        let entry = groups
            .entry((
                day.iso_week_label(),
                day.monday(),
                set.session_id.as_str(),
                set.exercise_id.as_str(),
            ))
            .or_insert((0, 0.0, 0, false));
        entry.0 += 1;
        if set.load_kg == Some(0.0) {
            continue;
        }
        let applicable = input
            .e1rm_applicable
            .get(&set.exercise_id)
            .copied()
            .unwrap_or(false);
        let e1rm = crate::history::set_e1rm_kg(
            set.load_kg,
            set.reps,
            set.rir,
            applicable,
            input.e1rm_max_usable_reps,
        );
        match (set.load_kg, e1rm) {
            (Some(load), Some(kg)) if kg != 0.0 => {
                entry.1 += load / kg;
                entry.2 += 1;
            }
            _ => {
                entry.3 = true;
            }
        }
    }
    let mut per_week: BTreeMap<String, (Date, f64)> = BTreeMap::new();
    let mut uncostable: BTreeMap<String, (Date, BTreeSet<String>)> = BTreeMap::new();
    for ((week, monday, _session, exercise_id), (sets, sum, count, poisoned)) in &groups {
        let Some(projection) = input.exercise_projection.get(*exercise_id) else {
            uncostable
                .entry(week.clone())
                .or_insert((*monday, BTreeSet::new()))
                .1
                .insert((*exercise_id).to_string());
            continue;
        };
        if !projection.high_fatigue_spinal {
            continue;
        }
        if projection
            .pattern
            .as_ref()
            .is_some_and(|pattern| spinal.excluded_patterns.contains(pattern))
        {
            continue;
        }
        let base = spinal
            .costs
            .get(*exercise_id)
            .copied()
            .or(projection.spinal_cost);
        let Some(base) = base else {
            uncostable
                .entry(week.clone())
                .or_insert((*monday, BTreeSet::new()))
                .1
                .insert((*exercise_id).to_string());
            continue;
        };
        let intensity = if *poisoned || *count == 0 {
            None
        } else {
            Some(sum / f64::from(*count))
        };
        let factor = band_factor(Some(f64::from(*sets)), &input.spinal.set_factors)
            * band_factor(intensity, &input.spinal.intensity_factors);
        let entry = per_week.entry(week.clone()).or_insert((*monday, 0.0));
        entry.1 += base * factor;
    }
    let weeks: Vec<String> = per_week.keys().cloned().collect();
    let selected: Vec<String> = weeks
        .iter()
        .skip(weeks.len().saturating_sub(required as usize))
        .cloned()
        .collect();
    // Uncostable work only fails the evaluation when it sits in
    // or after the earliest judged week: older gaps cannot move
    // the selected window.
    let earliest = selected
        .first()
        .and_then(|week| per_week.get(week))
        .map(|(monday, _)| *monday);
    let failure_exercises: Vec<String> = uncostable
        .values()
        .filter(|(monday, _)| earliest.is_none_or(|start| *monday >= start))
        .flat_map(|(_, ids)| ids.iter().cloned())
        .collect::<BTreeSet<_>>()
        .into_iter()
        .collect();
    let gaps: Vec<i64> = if selected.len() == required as usize {
        selected
            .windows(2)
            .map(|pair| per_week[&pair[1]].0.days_between(per_week[&pair[0]].0))
            .collect()
    } else {
        Vec::new()
    };
    let costs: BTreeMap<String, f64> = selected
        .iter()
        .map(|week| (week.clone(), (per_week[week].1 * 100.0).round() / 100.0))
        .collect();
    let cap = input.spinal.cap;
    let exercise_ids: Vec<String> = input
        .exercise_projection
        .iter()
        .filter(|(_, projection)| projection.high_fatigue_spinal)
        .map(|(id, _)| id.clone())
        .collect();
    let activated = selected.len() == required as usize
        && gaps.iter().all(|gap| *gap == 7)
        && costs.values().all(|cost| *cost > cap);
    let (status, error_code) = if !failure_exercises.is_empty() && !activated {
        ("failed", Some("spinal_cost_unavailable".to_string()))
    } else if activated {
        ("activated", None)
    } else {
        ("not_activated", None)
    };
    SpinalEvaluation {
        status: status.to_string(),
        trigger: "spinal_overload".to_string(),
        required_weeks: required,
        available_weeks: u32::try_from(weeks.len()).unwrap_or(u32::MAX),
        weeks: selected,
        gaps_days: gaps,
        cap,
        costs,
        exercise_ids,
        error_code,
        failure_exercise_ids: failure_exercises,
    }
}

fn link_matches(
    link: &ExerciseLink,
    exercise_id: &str,
    projection: Option<&DeloadProjection>,
) -> bool {
    if link.exercises.iter().any(|id| id == exercise_id) {
        return true;
    }
    // Pattern slugs (`pattern:<family>`) carry their pattern and
    // nothing else.
    let slug_pattern = exercise_id.strip_prefix("pattern:");
    let pattern = projection
        .and_then(|item| item.pattern.as_deref())
        .or(slug_pattern);
    if let Some(pattern) = pattern {
        if link.patterns.iter().any(|item| item == pattern) {
            return true;
        }
    }
    if let Some(projection) = projection {
        if link
            .muscles
            .iter()
            .any(|muscle| projection.primary_muscles.iter().any(|item| item == muscle))
        {
            return true;
        }
        if link
            .flags
            .iter()
            .any(|flag| projection.taxonomy_flags.iter().any(|item| item == flag))
        {
            return true;
        }
    }
    false
}

fn region_weight(input: &Facts, region: &DeloadRegionPolicy, exercise_id: &str) -> u32 {
    let projection = input.exercise_projection.get(exercise_id);
    if link_matches(&region.direct, exercise_id, projection) {
        input.load_weights.direct
    } else if link_matches(&region.indirect, exercise_id, projection) {
        input.load_weights.indirect
    } else {
        0
    }
}

fn linked_exercises(input: &Facts, region: &DeloadRegionPolicy) -> Vec<String> {
    let mut ids: BTreeSet<String> = BTreeSet::new();
    for exercise_id in input.exercise_projection.keys() {
        if region_weight(input, region, exercise_id) > 0 {
            ids.insert(exercise_id.clone());
        }
    }
    let covered: BTreeSet<Option<String>> = ids
        .iter()
        .map(|id| {
            input
                .exercise_projection
                .get(id)
                .and_then(|item| item.pattern.clone())
        })
        .collect();
    for pattern in region
        .direct
        .patterns
        .iter()
        .chain(&region.indirect.patterns)
    {
        if !covered.contains(&Some(pattern.clone())) {
            ids.insert(format!("pattern:{pattern}"));
        }
    }
    ids.into_iter().collect()
}

fn latest_symptom<'a>(
    input: &'a Facts,
    region: &str,
    session: Date,
) -> Option<&'a DeloadSymptomRow> {
    input
        .symptom_rows
        .iter()
        .filter(|row| {
            row.region == region
                && Date::parse_prefix(&row.logged_on).is_some_and(|day| day <= session)
        })
        .max_by(|a, b| a.logged_on.cmp(&b.logged_on).then(a.log_id.cmp(&b.log_id)))
}

fn exposure_reading<'a>(input: &'a Facts, region: &str, day: Date) -> Option<&'a DeloadSymptomRow> {
    let same_day = input
        .symptom_rows
        .iter()
        .filter(|row| row.region == region && Date::parse_prefix(&row.logged_on) == Some(day))
        .max_by_key(|row| row.log_id);
    if same_day.is_some() {
        return same_day;
    }
    let next = day.add_days(1);
    input
        .symptom_rows
        .iter()
        .filter(|row| {
            row.region == region
                && row.timing == "next_morning"
                && Date::parse_prefix(&row.logged_on) == Some(next)
        })
        .max_by_key(|row| row.log_id)
}

struct RunItem {
    exposure_on: String,
    level: u8,
    observed_on: String,
    timing: String,
    attributed_session_id: Option<String>,
    attributed_exercise_id: Option<String>,
    attribution_confidence: Option<String>,
}

fn attribution_scope(
    input: &Facts,
    region: &DeloadRegionPolicy,
    run: &[RunItem],
    linked: &[String],
    stale: bool,
) -> (DeloadScopeSource, Vec<AttributionRow>, Vec<AttributionNote>) {
    let local = &input.deload.policy.reactive.local;
    if local.scope != LocalDeloadScope::Attributed {
        return (DeloadScopeSource::Mapped, Vec::new(), Vec::new());
    }
    let supplied: Vec<&RunItem> = run
        .iter()
        .filter(|item| item.attributed_session_id.is_some())
        .collect();
    if supplied.is_empty() {
        return (DeloadScopeSource::Mapped, Vec::new(), Vec::new());
    }
    let note = |item: &RunItem, reason: &str| AttributionNote {
        exposure_on: item.exposure_on.clone(),
        reason: reason.to_string(),
        confidence: None,
        exercise_id: None,
    };
    if !region.attribution_scope_enabled {
        return (
            DeloadScopeSource::Mapped,
            Vec::new(),
            supplied
                .iter()
                .map(|item| note(item, "attribution_scope_disabled"))
                .collect(),
        );
    }
    if stale {
        return (
            DeloadScopeSource::Mapped,
            Vec::new(),
            supplied
                .iter()
                .map(|item| note(item, "stale_evidence"))
                .collect(),
        );
    }
    let mut usable: Vec<AttributionRow> = Vec::new();
    let mut notes: Vec<AttributionNote> = Vec::new();
    for item in supplied {
        let Some(exercise_id) = item.attributed_exercise_id.as_deref() else {
            notes.push(note(item, "session_only"));
            continue;
        };
        let confidence = item.attribution_confidence.as_deref();
        let allowed = confidence.is_some_and(|value| {
            local
                .scope_confidences
                .iter()
                .any(|item| item.as_str() == value)
        });
        if !allowed {
            let mut row = note(item, "low_confidence");
            row.confidence = confidence.map(str::to_string);
            notes.push(row);
            continue;
        }
        if !linked.iter().any(|id| id == exercise_id) {
            let mut row = note(item, "not_in_region_map");
            row.exercise_id = Some(exercise_id.to_string());
            notes.push(row);
            continue;
        }
        let label = input
            .exercise_projection
            .get(exercise_id)
            .map_or_else(|| exercise_id.to_string(), |item| item.label.clone());
        usable.push(AttributionRow {
            exercise_id: exercise_id.to_string(),
            label,
            confidence: confidence.unwrap_or_default().to_string(),
            exposure_on: item.exposure_on.clone(),
            region: region.region.clone(),
        });
    }
    if usable.is_empty() {
        return (DeloadScopeSource::Mapped, Vec::new(), notes);
    }
    // One row per lift, first qualifying exposure wins; the set,
    // not the single latest reading, is the safe scope.
    let mut unique: BTreeMap<String, AttributionRow> = BTreeMap::new();
    for row in usable {
        unique.entry(row.exercise_id.clone()).or_insert(row);
    }
    (
        DeloadScopeSource::Attributed,
        unique.into_values().collect(),
        notes,
    )
}

/// Qualifying regions, in configured order, with the local
/// evaluation diagnostic.
#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
fn local_evaluation(input: &Facts, session: Date) -> (Vec<LocalRegionEvidence>, LocalEvaluation) {
    let policy = &input.deload.policy;
    let scope_name = match policy.reactive.local.scope {
        LocalDeloadScope::Attributed => "attributed",
        LocalDeloadScope::Mapped => "mapped",
    };
    if !policy.enabled || !policy.reactive.enabled || !policy.reactive.local.enabled {
        return (
            Vec::new(),
            LocalEvaluation {
                status: "disabled".to_string(),
                regions: Vec::new(),
                scope: scope_name.to_string(),
                attribution_notes: Vec::new(),
                failures: Vec::new(),
            },
        );
    }
    let start = session.add_days(-i64::from(policy.reactive.local.lookback_days));
    let mut found: Vec<LocalRegionEvidence> = Vec::new();
    for region in input.injury_regions {
        if !region.deload_enabled {
            continue;
        }
        let Some(latest) = latest_symptom(input, &region.region, session) else {
            continue;
        };
        if latest.level == 0 {
            continue;
        }
        // Loaded dates: weighted working sets per date reaching
        // the region's minimum session load, inside the lookback.
        let mut load_by_date: BTreeMap<Date, u32> = BTreeMap::new();
        for set in input.working_sets {
            let Some(day) = Date::parse_prefix(&set.date) else {
                continue;
            };
            if day < start || day > session {
                continue;
            }
            let weight = region_weight(input, region, &set.exercise_id);
            if weight > 0 {
                *load_by_date.entry(day).or_insert(0) += weight;
            }
        }
        let loaded: Vec<Date> = load_by_date
            .into_iter()
            .filter(|(_, load)| *load >= region.min_session_load)
            .map(|(day, _)| day)
            .collect();
        let mut run: Vec<RunItem> = Vec::new();
        for day in loaded.iter().rev() {
            let Some(entry) = exposure_reading(input, &region.region, *day) else {
                continue; // unknown exposure: no evidence either way
            };
            if entry.level == 0 {
                break; // a clear reading ends the sequence
            }
            run.push(RunItem {
                exposure_on: day.iso(),
                level: entry.level,
                observed_on: entry.logged_on.clone(),
                timing: entry.timing.clone(),
                attributed_session_id: entry.attributed_session_id.clone(),
                attributed_exercise_id: entry.attributed_exercise_id.clone(),
                attribution_confidence: entry.attribution_confidence.clone(),
            });
            if run.len() >= policy.reactive.consecutive_flares as usize {
                break;
            }
        }
        if run.len() < policy.reactive.consecutive_flares as usize {
            continue;
        }
        let latest_day = Date::parse_prefix(&latest.logged_on).expect("validated");
        let age = u32::try_from(session.days_between(latest_day)).unwrap_or(u32::MAX);
        // A reading older than the staleness bound cannot support
        // a claim about today, so the deload stays and is flagged.
        let stale = age > region.max_entry_age_days;
        let linked = linked_exercises(input, region);
        let (scope_source, attribution, notes) =
            attribution_scope(input, region, &run, &linked, stale);
        let exercise_ids = if scope_source == DeloadScopeSource::Attributed {
            let mut ids: Vec<String> = attribution
                .iter()
                .map(|row| row.exercise_id.clone())
                .collect();
            ids.sort();
            ids.dedup();
            ids
        } else {
            linked
        };
        let mut patterns: Vec<String> = region
            .direct
            .patterns
            .iter()
            .chain(&region.indirect.patterns)
            .cloned()
            .collect();
        patterns.sort();
        patterns.dedup();
        found.push(LocalRegionEvidence {
            region: region.region.clone(),
            label: region.label.clone(),
            exposures: run
                .iter()
                .map(|item| ExposureEvidence {
                    exposure_on: item.exposure_on.clone(),
                    level: item.level,
                    observed_on: item.observed_on.clone(),
                    timing: item.timing.clone(),
                })
                .collect(),
            latest: LatestReading {
                level: latest.level,
                on: latest.logged_on.clone(),
                timing: latest.timing.clone(),
                age_days: age,
            },
            exercise_ids,
            patterns,
            scope_source,
            attribution,
            attribution_notes: notes,
            stale,
        });
    }
    let evaluation = LocalEvaluation {
        status: if found.is_empty() {
            "not_activated"
        } else {
            "activated"
        }
        .to_string(),
        regions: found.iter().map(|item| item.region.clone()).collect(),
        scope: scope_name.to_string(),
        attribution_notes: found
            .iter()
            .flat_map(|item| item.attribution_notes.iter().cloned())
            .collect(),
        failures: Vec::new(),
    };
    (found, evaluation)
}

/// The local evaluation when it was not asked for or another
/// trigger pre-empted it.
fn local_not_evaluated(input: &Facts) -> LocalEvaluation {
    LocalEvaluation {
        status: "not_evaluated".to_string(),
        regions: Vec::new(),
        scope: match input.deload.policy.reactive.local.scope {
            LocalDeloadScope::Attributed => "attributed",
            LocalDeloadScope::Mapped => "mapped",
        }
        .to_string(),
        attribution_notes: Vec::new(),
        failures: Vec::new(),
    }
}

fn scheduled_decision(event: &ScheduledEvent) -> DeloadDecisionFacts {
    DeloadDecisionFacts {
        trigger: DeloadTrigger::Scheduled,
        block_week: event.block_week,
        scope: DeloadScope::Full,
        scope_source: DeloadScopeSource::Mapped,
        attribution: Vec::new(),
        regions: Vec::new(),
        patterns: Vec::new(),
        exercise_ids: Vec::new(),
        evidence: DeloadEvidence::Scheduled(event.evidence.clone()),
        policy: String::new(),
        event_id: Some(event.evidence.event_id.clone()),
        schedule_anchor: Some(event.evidence.schedule_anchor.clone()),
        window_starts_on: Some(event.evidence.window_starts_on.clone()),
        window_ends_on: Some(event.evidence.window_ends_on.clone()),
        owner_decision: event.evidence.owner_decision,
        owner_decision_id: event.evidence.owner_decision_id,
        owner_decided_on: event.evidence.owner_decided_on.clone(),
        owner_reconsider_after: event.evidence.owner_reconsider_after.clone(),
    }
}

fn suggestion(event: &ScheduledEvent) -> DeloadSuggestionFacts {
    DeloadSuggestionFacts {
        trigger: DeloadTrigger::Scheduled,
        block_week: event.block_week,
        applied: false,
        evidence: DeloadEvidence::Scheduled(event.evidence.clone()),
        event_id: Some(event.evidence.event_id.clone()),
        schedule_anchor: Some(event.evidence.schedule_anchor.clone()),
        window_starts_on: Some(event.evidence.window_starts_on.clone()),
        window_ends_on: Some(event.evidence.window_ends_on.clone()),
        owner_decision: event.evidence.owner_decision,
        owner_decision_id: event.evidence.owner_decision_id,
        owner_decided_on: event.evidence.owner_decided_on.clone(),
        owner_reconsider_after: event.evidence.owner_reconsider_after.clone(),
    }
}

/// Derive the deload decision, suggestion and evaluation into
/// the document. Runs in `prepare` after safety, history and
/// volume: the triggers read symptom rows, continuity sets and
/// the taxonomy projection those passes validate.
///
/// # Errors
/// [`ResolveError::InvalidInput`] when policy or a raw schedule
/// row is malformed.
pub fn prepare_deload(out: &mut ResolverInput) -> Result<(), ResolveError> {
    let owned = OwnedFacts::from_full(out);
    let mut derived = derive(&owned.facts(out))?;
    if let Some(frozen) = &out.deload.frozen_decision {
        if out.deload.schedule.presentation != DeloadPresentation::None {
            return Err(invalid(
                "deload.frozen_decision requires schedule.presentation none",
            ));
        }
        derived.applied = Some(frozen.clone());
        out.deload.load_only = true;
    }
    out.deload.derived = Some(derived);
    Ok(())
}

/// Derive the deload facts from a narrow [`DeloadDocument`]: the
/// same derivation a prescription document runs in `prepare`,
/// over only the rows and policy the derivation reads. No
/// selection search runs and nothing is written.
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown
/// document version, [`ResolveError::InvalidInput`] when policy
/// or a raw row is malformed.
pub fn derive_deload_document(document: &DeloadDocument) -> Result<DerivedDeload, ResolveError> {
    if document.schema_version != SUPPORTED_SCHEMA_VERSION {
        return Err(ResolveError::UnsupportedSchemaVersion {
            found: serde_json::json!(document.schema_version),
            supported: vec![SUPPORTED_SCHEMA_VERSION],
        });
    }
    derive(&document.facts())
}

#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
fn derive(out: &Facts) -> Result<DerivedDeload, ResolveError> {
    validate_policy(out)?;
    let session = parse_date(out.date, "session")?;
    let presentation = out.deload.schedule.presentation;
    let policy_enabled = out.deload.policy.enabled;
    if presentation == DeloadPresentation::None || !policy_enabled {
        return Ok(DerivedDeload {
            applied: None,
            suggestion: None,
            scheduled: None,
            evaluation: DeloadEvaluation {
                status: if policy_enabled {
                    "not_evaluated"
                } else {
                    "disabled"
                }
                .to_string(),
                trigger: None,
                failures: Vec::new(),
                spinal: None,
                local: None,
                scheduled: None,
            },
            local_standing: LocalStanding {
                regions: Vec::new(),
                evaluation: if policy_enabled {
                    local_not_evaluated(out)
                } else {
                    local_evaluation(out, session).1
                },
            },
        });
    }
    let include_deferred = matches!(
        presentation,
        DeloadPresentation::Issuance | DeloadPresentation::Preview
    );
    let (scheduled, scheduled_eval) = scheduled_event(out, session, include_deferred);

    let (regions, local_eval_standing) = local_evaluation(out, session);

    // Reactive: spinal first, pre-empting local. A failed spinal
    // evaluation does not suppress the local trigger.
    let reactive_enabled = out.deload.policy.reactive.enabled;
    let (spinal_eval, reactive, local_eval, failures) = if reactive_enabled {
        let spinal = spinal_evaluation(out, session);
        if spinal.status == "activated" {
            let decision = DeloadDecisionFacts {
                trigger: DeloadTrigger::Reactive,
                block_week: block_week(out, session),
                scope: DeloadScope::SpinalCost,
                scope_source: DeloadScopeSource::Spinal,
                attribution: Vec::new(),
                regions: Vec::new(),
                patterns: Vec::new(),
                exercise_ids: spinal.exercise_ids.clone(),
                evidence: DeloadEvidence::Spinal(SpinalEvidence {
                    required_weeks: spinal.required_weeks,
                    available_weeks: spinal.available_weeks,
                    weeks: spinal.weeks.clone(),
                    gaps_days: spinal.gaps_days.clone(),
                    cap: spinal.cap,
                    costs: spinal.costs.clone(),
                    exercise_ids: spinal.exercise_ids.clone(),
                }),
                policy: "reactive.spinal.v1".to_string(),
                event_id: None,
                schedule_anchor: None,
                window_starts_on: None,
                window_ends_on: None,
                owner_decision: None,
                owner_decision_id: None,
                owner_decided_on: None,
                owner_reconsider_after: None,
            };
            let local = local_not_evaluated(out);
            (Some(spinal), Some(decision), Some(local), Vec::new())
        } else {
            let failures = if spinal.status == "failed" {
                vec![DeloadFailure {
                    trigger: "spinal_overload".to_string(),
                    error_code: spinal
                        .error_code
                        .clone()
                        .unwrap_or_else(|| "spinal_cost_unavailable".to_string()),
                    exercise_ids: spinal.failure_exercise_ids.clone(),
                    detail: None,
                }]
            } else {
                Vec::new()
            };
            let decision = if regions.is_empty() {
                None
            } else {
                let sources: BTreeSet<&str> = regions
                    .iter()
                    .map(|item| item.scope_source.as_str())
                    .collect();
                let scope_source = if sources == BTreeSet::from(["attributed"]) {
                    DeloadScopeSource::Attributed
                } else if sources.contains("attributed") {
                    DeloadScopeSource::Mixed
                } else {
                    DeloadScopeSource::Mapped
                };
                let mut attribution: Vec<AttributionRow> = regions
                    .iter()
                    .flat_map(|item| item.attribution.iter().cloned())
                    .collect();
                attribution.sort_by(|a, b| {
                    a.region
                        .cmp(&b.region)
                        .then(a.exercise_id.cmp(&b.exercise_id))
                });
                Some(DeloadDecisionFacts {
                    trigger: DeloadTrigger::ReactiveLocal,
                    block_week: block_week(out, session),
                    scope: DeloadScope::Local,
                    scope_source,
                    attribution,
                    regions: regions.iter().map(|item| item.region.clone()).collect(),
                    patterns: regions
                        .iter()
                        .flat_map(|item| item.patterns.iter().cloned())
                        .collect::<BTreeSet<_>>()
                        .into_iter()
                        .collect(),
                    exercise_ids: regions
                        .iter()
                        .flat_map(|item| item.exercise_ids.iter().cloned())
                        .collect::<BTreeSet<_>>()
                        .into_iter()
                        .collect(),
                    evidence: DeloadEvidence::Local(LocalEvidence {
                        regions: regions.clone(),
                    }),
                    policy: "reactive.local.v1".to_string(),
                    event_id: None,
                    schedule_anchor: None,
                    window_starts_on: None,
                    window_ends_on: None,
                    owner_decision: None,
                    owner_decision_id: None,
                    owner_decided_on: None,
                    owner_reconsider_after: None,
                })
            };
            (
                Some(spinal),
                decision,
                Some(local_eval_standing.clone()),
                failures,
            )
        }
    } else {
        (None, None, Some(local_eval_standing.clone()), Vec::new())
    };

    let status = if !reactive_enabled {
        "disabled"
    } else if spinal_eval
        .as_ref()
        .is_some_and(|spinal| spinal.status == "activated")
    {
        "activated"
    } else if spinal_eval
        .as_ref()
        .is_some_and(|spinal| spinal.status == "failed")
    {
        "failed"
    } else {
        "not_activated"
    };
    let trigger = if status == "activated" {
        Some("spinal_overload".to_string())
    } else {
        None
    };

    // Composition by presentation. An accepted scheduled event
    // is the owner's choice and overrides reactive; automatic
    // scope never becomes full; a suggestion coexists with an
    // applied reactive scope.
    let mut applied: Option<DeloadDecisionFacts> = None;
    let mut suggested: Option<DeloadSuggestionFacts> = None;
    match presentation {
        DeloadPresentation::Issuance | DeloadPresentation::Preview => {
            let accepted = scheduled.as_ref().is_some_and(|event| {
                event.evidence.owner_decision == Some(OwnerDecision::Accepted)
            });
            if accepted {
                applied = scheduled.as_ref().map(scheduled_decision);
            } else {
                applied = reactive;
            }
            if let Some(event) = &scheduled {
                let presentable = out.deload.schedule.pending_owner_decision.is_none()
                    && (event.evidence.owner_decision.is_none()
                        || (presentation == DeloadPresentation::Preview
                            && event.evidence.owner_decision == Some(OwnerDecision::Deferred))
                        || deferral_reconsiderable(
                            event,
                            out.deload.schedule.issuance_id.as_deref(),
                        ));
                if !accepted && presentable {
                    suggested = Some(suggestion(event));
                }
            }
        }
        DeloadPresentation::Forecast => {
            applied = reactive;
            if let Some(event) = &scheduled {
                if event.evidence.owner_decision.is_none() {
                    suggested = Some(suggestion(event));
                }
            }
        }
        DeloadPresentation::CliConfirmed | DeloadPresentation::CliUnconfirmed => {
            if reactive.is_some() {
                applied = reactive;
            } else if let Some(event) = &scheduled {
                if presentation == DeloadPresentation::CliConfirmed {
                    applied = Some(scheduled_decision(event));
                } else {
                    suggested = Some(suggestion(event));
                }
            }
        }
        DeloadPresentation::None => unreachable!("handled above"),
    }

    let scheduled_facts = scheduled.as_ref().map(suggestion);
    Ok(DerivedDeload {
        applied,
        suggestion: suggested,
        scheduled: scheduled_facts,
        evaluation: DeloadEvaluation {
            status: status.to_string(),
            trigger,
            failures,
            spinal: spinal_eval,
            local: local_eval,
            scheduled: Some(scheduled_eval),
        },
        local_standing: LocalStanding {
            regions,
            evaluation: local_eval_standing,
        },
    })
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{
        BreakRow, ExerciseLink, HistorySet, OwnerDecision, PostponementRow, ScheduledDecisionRow,
        SymptomRow,
    };
    use crate::test_support::input;

    fn due_doc() -> ResolverInput {
        // Session 2027-01-04; anchor six weeks earlier puts the
        // session on day one of the week-6 window.
        let mut doc = input();
        doc.calendar.block_start_date = Some("2026-11-30".to_string());
        doc.deload.schedule.presentation = DeloadPresentation::Issuance;
        doc.deload.schedule.issuance_id = Some("issue-1".to_string());
        doc
    }

    fn derived(doc: &ResolverInput) -> DerivedDeload {
        let mut out = doc.clone();
        prepare_deload(&mut out).unwrap();
        out.deload.derived.unwrap()
    }

    fn decision_row(
        id: u64,
        event_id: &str,
        decision: OwnerDecision,
        reconsider: Option<&str>,
    ) -> ScheduledDecisionRow {
        ScheduledDecisionRow {
            decision_id: id,
            event_id: event_id.to_string(),
            schedule_anchor: "2026-11-30".to_string(),
            window_starts_on: "2027-01-04".to_string(),
            window_ends_on: "2027-01-10".to_string(),
            decision,
            decided_at: "2027-01-04T08:00:00".to_string(),
            consumed_by_issuance_id: None,
            reconsider_after_issuance_id: reconsider.map(str::to_string),
        }
    }

    #[test]
    fn due_scheduled_event_is_suggested_with_event_identity() {
        let result = derived(&due_doc());
        assert!(result.applied.is_none());
        let suggestion = result.suggestion.unwrap();
        assert_eq!(suggestion.block_week, Some(6));
        assert_eq!(
            suggestion.event_id.as_deref(),
            Some("scheduled:2026-11-30:2027-01-04")
        );
        assert_eq!(result.evaluation.scheduled.unwrap().status, "due");
    }

    #[test]
    fn accepted_scheduled_applies_full_and_dismissed_stays_quiet() {
        let mut doc = due_doc();
        doc.deload.schedule.decisions = vec![decision_row(
            1,
            "scheduled:2026-11-30:2027-01-04",
            OwnerDecision::Accepted,
            None,
        )];
        let result = derived(&doc);
        let applied = result.applied.unwrap();
        assert_eq!(applied.trigger, DeloadTrigger::Scheduled);
        assert_eq!(applied.scope, DeloadScope::Full);
        assert!(result.suggestion.is_none());

        doc.deload.schedule.decisions = vec![decision_row(
            1,
            "scheduled:2026-11-30:2027-01-04",
            OwnerDecision::Dismissed,
            None,
        )];
        let result = derived(&doc);
        assert!(result.applied.is_none() && result.suggestion.is_none());
        // Read-only surfaces still report the standing event and
        // the owner's dismissal from the scheduled facts.
        let scheduled = result.scheduled.unwrap();
        assert_eq!(scheduled.owner_decision, Some(OwnerDecision::Dismissed));
        assert_eq!(scheduled.owner_decision_id, Some(1));
    }

    #[test]
    fn deferral_presentability_is_decided_by_issuance() {
        let mut doc = due_doc();
        doc.deload.schedule.decisions = vec![decision_row(
            1,
            "scheduled:2026-11-30:2027-01-04",
            OwnerDecision::Deferred,
            Some("issue-1"),
        )];
        // Same issuance: covered, not presented again.
        assert!(derived(&doc).suggestion.is_none());
        // Next issuance asks again.
        doc.deload.schedule.issuance_id = Some("issue-2".to_string());
        assert!(derived(&doc).suggestion.is_some());
        // Unissued deferral is spent, not re-asked.
        doc.deload.schedule.decisions[0].reconsider_after_issuance_id =
            Some("unissued".to_string());
        assert!(derived(&doc).suggestion.is_none());
    }

    #[test]
    fn pending_deferral_presents_after_its_window() {
        let mut doc = due_doc();
        doc.session.date = "2027-01-20".to_string();
        doc.deload.schedule.decisions = vec![decision_row(
            1,
            "scheduled:2026-11-30:2027-01-04",
            OwnerDecision::Deferred,
            Some("issue-0"),
        )];
        let result = derived(&doc);
        let suggestion = result.suggestion.unwrap();
        assert_eq!(suggestion.block_week, None);
        assert_eq!(
            result.evaluation.scheduled.unwrap().status,
            "deferred_pending"
        );
    }

    #[test]
    fn covering_break_suppresses_and_break_end_reanchors() {
        let mut doc = due_doc();
        doc.deload.schedule.breaks = vec![BreakRow {
            break_id: 1,
            starts_on: "2027-01-01".to_string(),
            ends_on: "2027-01-10".to_string(),
            cancels_break_id: None,
        }];
        let result = derived(&doc);
        assert!(result.suggestion.is_none());
        assert_eq!(
            result.evaluation.scheduled.unwrap().status,
            "suppressed_break"
        );
        // A cancelled break does not suppress.
        doc.deload.schedule.breaks.push(BreakRow {
            break_id: 2,
            starts_on: "2027-01-01".to_string(),
            ends_on: "2027-01-10".to_string(),
            cancels_break_id: Some(1),
        });
        assert!(derived(&doc).suggestion.is_some());
    }

    #[test]
    fn postponement_reanchors_the_window() {
        let mut doc = due_doc();
        doc.deload.schedule.postponements = vec![PostponementRow {
            postponement_id: 1,
            recorded_on: "2027-01-02".to_string(),
            postponed_until: "2027-01-04".to_string(),
        }];
        let result = derived(&doc);
        let suggestion = result.suggestion.unwrap();
        // Anchor moves so the window starts at postponed_until.
        assert_eq!(suggestion.schedule_anchor.as_deref(), Some("2026-11-30"));
        assert_eq!(suggestion.window_starts_on.as_deref(), Some("2027-01-04"));
        match suggestion.evidence {
            DeloadEvidence::Scheduled(evidence) => {
                assert!(evidence.postponed_window_reached);
            }
            other => panic!("expected scheduled evidence, got {other:?}"),
        }
    }

    fn set(id: u64, session: &str, exercise: &str, date: &str) -> HistorySet {
        HistorySet {
            set_id: id,
            session_id: session.to_string(),
            exercise_id: exercise.to_string(),
            date: date.to_string(),
            load_kg: Some(100.0),
            load_basis: Some("external".to_string()),
            reps: Some(5.0),
            rir: Some(2.0),
            is_working_set: true,
            flags: Vec::new(),
            velocity_mps: None,
        }
    }

    #[test]
    fn spinal_trigger_needs_consecutive_over_cap_weeks() {
        let mut doc = due_doc();
        doc.calendar.block_start_date = None;
        // High-fatigue squat work in the two ISO weeks before and
        // including the session week, cost over the cap of 6.
        for projection in doc.volume.exercise_projection.values_mut() {
            projection.high_fatigue_spinal = true;
            projection.spinal_cost = Some(4.0);
        }
        doc.history.continuity_sets = vec![
            set(1, "s1", "a", "2026-12-28"),
            set(2, "s1", "a", "2026-12-28"),
            set(3, "s2", "a", "2027-01-04"),
            set(4, "s2", "a", "2027-01-04"),
        ];
        let result = derived(&doc);
        // One exposure per week at base 4: under cap, no deload.
        assert!(result.applied.is_none());
        doc.constraints.spinal.cap = 3.0;
        let result = derived(&doc);
        let applied = result.applied.unwrap();
        assert_eq!(applied.trigger, DeloadTrigger::Reactive);
        assert_eq!(applied.scope, DeloadScope::SpinalCost);
        assert_eq!(applied.scope_source, DeloadScopeSource::Spinal);
        assert_eq!(result.evaluation.status, "activated");
        assert_eq!(result.evaluation.local.unwrap().status, "not_evaluated");
    }

    #[test]
    fn uncostable_spinal_work_fails_the_evaluation_not_the_build() {
        let mut doc = due_doc();
        doc.calendar.block_start_date = None;
        doc.history.continuity_sets = vec![set(1, "s1", "unknown_lift", "2027-01-04")];
        let result = derived(&doc);
        assert!(result.applied.is_none());
        assert_eq!(result.evaluation.status, "failed");
        assert_eq!(
            result.evaluation.failures[0].error_code,
            "spinal_cost_unavailable"
        );
        assert_eq!(
            result.evaluation.failures[0].exercise_ids,
            vec!["unknown_lift".to_string()]
        );
    }

    fn local_doc() -> ResolverInput {
        let mut doc = due_doc();
        doc.calendar.block_start_date = None;
        // Knee region linked to squat pattern; two loaded
        // exposures with flare readings inside the lookback.
        let mut region = doc.safety.injury_regions[0].clone();
        region.region = "knee".to_string();
        region.label = "Knee".to_string();
        region.attribution_scope_enabled = true;
        region.direct = ExerciseLink {
            patterns: vec!["squat".to_string()],
            muscles: Vec::new(),
            flags: Vec::new(),
            exercises: Vec::new(),
        };
        doc.safety.injury_regions = vec![region];
        doc.history.continuity_sets = vec![
            set(1, "s1", "a", "2026-12-28"),
            set(2, "s2", "a", "2027-01-02"),
        ];
        let symptom = |id: u64, day: &str, level: u8| SymptomRow {
            log_id: id,
            region: "knee".to_string(),
            logged_on: day.to_string(),
            recorded_on: day.to_string(),
            timing: "post_session".to_string(),
            level,
            attributed_session_id: None,
            attributed_exercise_id: None,
            attribution_confidence: None,
        };
        doc.safety.symptom_rows = vec![symptom(1, "2026-12-28", 2), symptom(2, "2027-01-02", 3)];
        doc
    }

    #[test]
    fn local_standing_survives_a_decision_that_takes_precedence() {
        // In force: the standing rows are the decision's own evidence.
        let result = derived(&local_doc());
        let DeloadEvidence::Local(evidence) = result.applied.unwrap().evidence else {
            panic!("local evidence expected");
        };
        assert_eq!(result.local_standing.regions, evidence.regions);

        // The spinal trigger pre-empts local: the decision and its
        // evaluation say so, the flaring region is still reported.
        let mut doc = local_doc();
        for projection in doc.volume.exercise_projection.values_mut() {
            projection.high_fatigue_spinal = true;
            projection.spinal_cost = Some(4.0);
        }
        doc.history.continuity_sets = vec![
            set(1, "s1", "a", "2026-12-28"),
            set(2, "s2", "a", "2027-01-04"),
        ];
        doc.safety.symptom_rows[1].logged_on = "2027-01-04".to_string();
        doc.constraints.spinal.cap = 1.0;
        let result = derived(&doc);
        assert_eq!(result.applied.unwrap().trigger, DeloadTrigger::Reactive);
        assert_eq!(result.evaluation.local.unwrap().status, "not_evaluated");
        assert_eq!(result.local_standing.evaluation.status, "activated");
        assert_eq!(result.local_standing.regions[0].region, "knee");

        // Policy off: no rows, and the reason is stated.
        let mut doc = local_doc();
        doc.deload.policy.reactive.local.enabled = false;
        let result = derived(&doc);
        assert!(result.local_standing.regions.is_empty());
        assert_eq!(result.local_standing.evaluation.status, "disabled");
    }

    #[test]
    fn local_trigger_unions_scope_and_attribution_narrows() {
        let result = derived(&local_doc());
        let applied = result.applied.unwrap();
        assert_eq!(applied.trigger, DeloadTrigger::ReactiveLocal);
        assert_eq!(applied.scope_source, DeloadScopeSource::Mapped);
        assert_eq!(applied.exercise_ids, vec!["a".to_string(), "b".to_string()]);

        // Attributed to `a` with a qualifying confidence: narrows.
        let mut doc = local_doc();
        for row in &mut doc.safety.symptom_rows {
            row.attributed_session_id = Some("s1".to_string());
            row.attributed_exercise_id = Some("a".to_string());
            row.attribution_confidence = Some("strong".to_string());
        }
        let applied = derived(&doc).applied.unwrap();
        assert_eq!(applied.scope_source, DeloadScopeSource::Attributed);
        assert_eq!(applied.exercise_ids, vec!["a".to_string()]);

        // Region flag off keeps the map and names why.
        doc.safety.injury_regions[0].attribution_scope_enabled = false;
        let applied = derived(&doc).applied.unwrap();
        assert_eq!(applied.scope_source, DeloadScopeSource::Mapped);
        match applied.evidence {
            DeloadEvidence::Local(evidence) => {
                assert_eq!(
                    evidence.regions[0].attribution_notes[0].reason,
                    "attribution_scope_disabled"
                );
            }
            other => panic!("expected local evidence, got {other:?}"),
        }
    }

    #[test]
    fn clear_reading_ends_the_local_run() {
        let mut doc = local_doc();
        doc.safety.symptom_rows[1].level = 0;
        assert!(derived(&doc).applied.is_none());
    }

    #[test]
    fn forecast_preview_and_pending_overlay_compose_distinctly() {
        // Forecast: even an accepted scheduled event is only a
        // suggestion while the owner decision is absent, and is
        // quiet once a decision exists.
        let mut doc = due_doc();
        doc.deload.schedule.presentation = DeloadPresentation::Forecast;
        let result = derived(&doc);
        assert!(result.applied.is_none() && result.suggestion.is_some());
        doc.deload.schedule.decisions = vec![decision_row(
            1,
            "scheduled:2026-11-30:2027-01-04",
            OwnerDecision::Accepted,
            None,
        )];
        let result = derived(&doc);
        assert!(result.applied.is_none() && result.suggestion.is_none());

        // Preview: a deferred event is presentable without an
        // issuance id.
        let mut doc = due_doc();
        doc.deload.schedule.presentation = DeloadPresentation::Preview;
        doc.deload.schedule.issuance_id = None;
        doc.deload.schedule.decisions = vec![decision_row(
            1,
            "scheduled:2026-11-30:2027-01-04",
            OwnerDecision::Deferred,
            Some("issue-1"),
        )];
        assert!(derived(&doc).suggestion.is_some());

        // Pending overlay: the owner's just-given answer applies
        // before the ledger row lands, and suppresses suggestion.
        let mut doc = due_doc();
        doc.deload.schedule.pending_owner_decision = Some(OwnerDecision::Accepted);
        doc.deload.schedule.pending_event_id = Some("scheduled:2026-11-30:2027-01-04".to_string());
        let result = derived(&doc);
        assert_eq!(result.applied.unwrap().scope, DeloadScope::Full);
        assert!(result.suggestion.is_none());
    }

    #[test]
    fn pending_overlay_clears_the_previous_ledger_identity() {
        let mut doc = due_doc();
        doc.deload.schedule.decisions = vec![decision_row(
            1,
            "scheduled:2026-11-30:2027-01-04",
            OwnerDecision::Deferred,
            Some("issue-1"),
        )];
        doc.deload.schedule.pending_owner_decision = Some(OwnerDecision::Accepted);
        doc.deload.schedule.pending_event_id = Some("scheduled:2026-11-30:2027-01-04".to_string());
        let result = derived(&doc);
        let applied = result.applied.unwrap();
        assert_eq!(applied.owner_decision, Some(OwnerDecision::Accepted));
        assert!(applied.owner_decision_id.is_none());
        assert!(applied.owner_decided_on.is_none());
        assert!(applied.owner_reconsider_after.is_none());
        assert!(result.suggestion.is_none());
    }

    #[test]
    fn stale_local_evidence_keeps_deload_and_region_map() {
        let mut doc = local_doc();
        doc.safety.injury_regions[0].max_entry_age_days = 1;
        for row in &mut doc.safety.symptom_rows {
            row.attributed_session_id = Some("s1".to_string());
            row.attributed_exercise_id = Some("a".to_string());
            row.attribution_confidence = Some("strong".to_string());
        }
        let applied = derived(&doc).applied.unwrap();
        assert_eq!(applied.scope_source, DeloadScopeSource::Mapped);
        assert_eq!(applied.exercise_ids, vec!["a".to_string(), "b".to_string()]);
        match applied.evidence {
            DeloadEvidence::Local(evidence) => {
                assert!(evidence.regions[0].stale);
                assert_eq!(
                    evidence.regions[0].attribution_notes[0].reason,
                    "stale_evidence"
                );
            }
            other => panic!("expected local evidence, got {other:?}"),
        }
    }

    #[test]
    fn mixed_local_regions_union_in_configured_order() {
        let mut doc = local_doc();
        for row in &mut doc.safety.symptom_rows {
            row.attributed_session_id = Some("s1".to_string());
            row.attributed_exercise_id = Some("a".to_string());
            row.attribution_confidence = Some("strong".to_string());
        }
        let mut shoulder = doc.safety.injury_regions[0].clone();
        shoulder.region = "shoulder".to_string();
        shoulder.label = "Shoulder".to_string();
        shoulder.attribution_scope_enabled = false;
        doc.safety.injury_regions = vec![shoulder, doc.safety.injury_regions[0].clone()];
        doc.safety.symptom_rows.extend([
            SymptomRow {
                log_id: 3,
                region: "shoulder".to_string(),
                logged_on: "2026-12-28".to_string(),
                recorded_on: "2026-12-28".to_string(),
                timing: "post_session".to_string(),
                level: 2,
                attributed_session_id: None,
                attributed_exercise_id: None,
                attribution_confidence: None,
            },
            SymptomRow {
                log_id: 4,
                region: "shoulder".to_string(),
                logged_on: "2027-01-02".to_string(),
                recorded_on: "2027-01-02".to_string(),
                timing: "post_session".to_string(),
                level: 3,
                attributed_session_id: None,
                attributed_exercise_id: None,
                attribution_confidence: None,
            },
        ]);
        let applied = derived(&doc).applied.unwrap();
        assert_eq!(applied.scope_source, DeloadScopeSource::Mixed);
        assert_eq!(
            applied.regions,
            vec!["shoulder".to_string(), "knee".to_string()]
        );
        assert_eq!(applied.exercise_ids, vec!["a".to_string(), "b".to_string()]);
        assert_eq!(applied.patterns, vec!["squat".to_string()]);
        assert_eq!(applied.attribution.len(), 1);
        assert_eq!(applied.attribution[0].region, "knee");
    }

    #[test]
    fn malformed_policy_and_rows_are_rejected() {
        let mut doc = due_doc();
        doc.deload.policy.scheduled.every_weeks = 0;
        let mut out = doc.clone();
        assert!(prepare_deload(&mut out).is_err());
        let mut doc = due_doc();
        doc.deload.policy.reactive.local.scope_confidences.clear();
        let mut out = doc.clone();
        assert!(prepare_deload(&mut out).is_err());
        let mut doc = due_doc();
        doc.deload.schedule.breaks = vec![BreakRow {
            break_id: 1,
            starts_on: "2027-01-10".to_string(),
            ends_on: "2027-01-01".to_string(),
            cancels_break_id: None,
        }];
        let mut out = doc;
        assert!(prepare_deload(&mut out).is_err());
    }

    #[test]
    fn presentation_none_derives_nothing_but_validates() {
        let mut doc = due_doc();
        doc.deload.schedule.presentation = DeloadPresentation::None;
        let result = derived(&doc);
        assert!(result.applied.is_none() && result.suggestion.is_none());
        assert_eq!(result.evaluation.status, "not_evaluated");
    }
    /// The narrow document carrying exactly the facts a full
    /// document carries, assembled through the same conversion
    /// the prescription path derives through.
    fn narrow_from_full(doc: &ResolverInput) -> DeloadDocument {
        let owned = OwnedFacts::from_full(doc);
        DeloadDocument {
            schema_version: doc.schema_version,
            date: doc.session.date.clone(),
            block_start_date: doc.calendar.block_start_date.clone(),
            deload: doc.deload.clone(),
            symptom_rows: owned.symptom_rows,
            injury_regions: owned.injury_regions,
            load_weights: doc.safety.load_weights,
            working_sets: owned.working_sets,
            e1rm_applicable: doc.history.e1rm_applicable.clone(),
            e1rm_max_usable_reps: doc.history.e1rm_policy.max_usable_reps,
            exercise_projection: owned.exercise_projection,
            spinal: owned.spinal,
        }
    }

    #[test]
    fn narrow_document_matches_full_document_derivation_exactly() {
        // Corpus: every composition the derivation can produce —
        // suggested/accepted/dismissed/deferred scheduled events,
        // spinal and local reactive scopes, an uncostable spinal
        // failure, and the disabled/none presentations. The
        // narrow document must reproduce the full document's
        // facts bit for bit, floats included.
        let mut scenarios: Vec<ResolverInput> = Vec::new();
        scenarios.push(due_doc());
        for decision in [
            OwnerDecision::Accepted,
            OwnerDecision::Dismissed,
            OwnerDecision::Deferred,
        ] {
            let mut doc = due_doc();
            doc.deload.schedule.decisions = vec![decision_row(
                1,
                "scheduled:2026-11-30:2027-01-04",
                decision,
                Some("issue-0"),
            )];
            scenarios.push(doc);
        }
        let mut doc = due_doc();
        doc.deload.schedule.presentation = DeloadPresentation::Forecast;
        scenarios.push(doc);
        let mut doc = due_doc();
        doc.deload.schedule.presentation = DeloadPresentation::None;
        scenarios.push(doc);
        let mut doc = due_doc();
        doc.deload.policy.enabled = false;
        scenarios.push(doc);
        scenarios.push(local_doc());
        let mut doc = local_doc();
        for row in &mut doc.safety.symptom_rows {
            row.attributed_session_id = Some("s1".to_string());
            row.attributed_exercise_id = Some("a".to_string());
            row.attribution_confidence = Some("strong".to_string());
        }
        scenarios.push(doc);
        let mut doc = due_doc();
        doc.calendar.block_start_date = None;
        doc.history.continuity_sets = vec![set(1, "s1", "unknown_lift", "2027-01-04")];
        scenarios.push(doc);
        // Spinal reactive scope over the cap.
        let mut doc = due_doc();
        doc.calendar.block_start_date = None;
        for projection in doc.volume.exercise_projection.values_mut() {
            projection.high_fatigue_spinal = true;
            projection.spinal_cost = Some(4.0);
        }
        doc.history.continuity_sets = vec![
            set(1, "s1", "a", "2026-12-28"),
            set(2, "s1", "a", "2026-12-28"),
            set(3, "s2", "a", "2027-01-04"),
            set(4, "s2", "a", "2027-01-04"),
        ];
        doc.constraints.spinal.cap = 3.0;
        scenarios.push(doc);

        for doc in &scenarios {
            let full = derived(doc);
            let narrow = derive_deload_document(&narrow_from_full(doc)).unwrap();
            assert_eq!(full, narrow);
            // And through JSON, the wire a shell actually carries.
            let json = serde_json::to_string(&narrow_from_full(doc)).unwrap();
            let parsed: DeloadDocument = serde_json::from_str(&json).unwrap();
            assert_eq!(derive_deload_document(&parsed).unwrap(), full);
        }

        // An unknown narrow-document version is rejected, never
        // guessed at.
        let mut narrow = narrow_from_full(&due_doc());
        narrow.schema_version = SUPPORTED_SCHEMA_VERSION + 1;
        assert_eq!(
            derive_deload_document(&narrow).unwrap_err().code(),
            "unsupported_schema_version"
        );
    }
}

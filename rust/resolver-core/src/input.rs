//! Input document: everything resolved, nothing to interpret.
//!
//! The exporter (`tools/export_resolver_input.py`) resolves template, catalogue,
//! taxonomy, settings and history-derived facts into this document. The core
//! never reads YAML, SQLite or the clock. Missing data is explicit (`None` /
//! `Unknown`), never an optimistic default.
//!
//! Non-determinism is acceptable (owner decision, issue #80): no field here
//! promises that the same input yields the same output. `settings.dwell.seed`
//! is optional and exists so tests (and anyone who wants it) can pin the
//! dwell draw; when absent the implementation may draw freely.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

/// The only input schema version this build understands.
pub const SUPPORTED_SCHEMA_VERSION: u32 = 1;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One session to resolve: resolved facts only, nothing to interpret.
pub struct ResolverInput {
    /// Schema version of this document. Unknown versions are rejected, not guessed.
    pub schema_version: u32,
    /// Which session is being resolved.
    pub session: Session,
    /// Slots in template order. Candidate pools are in catalogue order.
    pub slots: Vec<SlotInput>,
    /// Exactly one alternative slot per group is emitted.
    #[serde(default)]
    pub choose_one_groups: Vec<ChooseOneGroup>,
    /// Hard constraints and targets for this session/week.
    pub constraints: Constraints,
    /// Algorithm settings; only criterion order is configurable policy,
    /// hierarchy and class values are code.
    pub settings: Settings,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Session identity. A label for the document; core reads no clock.
pub struct Session {
    /// ISO date, `YYYY-MM-DD`.
    pub date: String,
    /// Session type id, e.g. `squat`, `hinge`, `bench_squat`, `bench_hinge`.
    pub session_type: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Slot role; drives which role-quality criteria apply.
pub enum Role {
    Main,
    Secondary,
    Accessory,
    /// Power work: prescribed by intent/quality, not a load target.
    Power,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One template slot with its finite explicit candidate pool.
pub struct SlotInput {
    /// Slot id, unique within the session.
    pub id: String,
    /// Role for quality comparison.
    pub role: Role,
    /// Non-negotiable session structure.
    pub essential: bool,
    /// Prescription scheme for whoever fills the slot; belongs to the
    /// slot alternative, not the exercise.
    pub scheme: Scheme,
    /// Patterns a candidate may have and still fill this slot (hard eligibility).
    pub permitted_patterns: Vec<String>,
    /// Exercise actually performed in this slot in the last completed session
    /// of the same type, if known. Feeds main-lift specificity; `None` is neutral.
    pub previous_exercise_id: Option<String>,
    /// Finite explicit candidate pool, in catalogue order. Nothing outside
    /// this pool may be chosen. Ineligible candidates stay in the pool with
    /// the facts that exclude them, so diagnostics can name every exclusion.
    pub candidates: Vec<Candidate>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Alternative slots of which exactly one is emitted, with its own
/// scheme/pool; coverage and volume count only the chosen alternative.
pub struct ChooseOneGroup {
    /// Group id, unique within the session.
    pub id: String,
    /// Alternative slot ids, in template order. Exactly one is emitted.
    pub slot_ids: Vec<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// How a slot's working load is derived (P2).
pub enum LoadSource {
    E1rm,
    DoubleProgression,
    Bodyweight,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Prescription scheme carried by a slot alternative.
pub struct Scheme {
    /// Working sets.
    pub sets: u32,
    /// Rep range low (seconds for time-based candidates).
    pub reps_low: u32,
    /// Rep range high (seconds for time-based candidates).
    pub reps_high: u32,
    /// `None` for power / quality-stop work with no RIR target.
    pub rir_low: Option<u32>,
    pub rir_high: Option<u32>,
    /// Rest between sets; feeds time estimate.
    pub rest_seconds: Option<u32>,
    /// Load derivation for this slot.
    pub load_source: LoadSource,
    /// Power scheme: intent/quality, not a load target.
    pub power: bool,
    /// Stop rule for power work instead of an RIR target, when configured.
    pub quality_stop: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Demand level for one dimension. Dimension-specific claim, not a
/// fatigue score and not comparable across dimensions.
pub enum DemandLevel {
    Unknown,
    Low,
    Moderate,
    High,
}

/// Ordinal selection tax, 1 (low) to 3 (high) per axis. Missing tax is
/// `None` on the candidate, never assumed cheap.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SelectionTax {
    /// Axial/spinal tax ordinal.
    pub axial: u8,
    /// Systemic tax ordinal.
    pub systemic: u8,
    /// Skill tax ordinal.
    pub skill: u8,
    /// Range-of-motion tax ordinal.
    pub rom: u8,
}

/// Explicit athlete rating. `None` on candidate = unrated, distinct
/// from every rating here.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Suitability {
    /// Athlete can perform it.
    pub can_do: bool,
    /// Athlete is willing to perform it.
    pub will_do: bool,
    /// It feels bad / provokes symptoms.
    pub feels_bad: bool,
}

/// Precomputed load basis. `None` on the candidate means unknown: a load must
/// never be invented from it.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct E1rmBasis {
    /// Estimated 1RM in kg.
    pub kg: f64,
    /// Selector quality label from the exporter, e.g. `ok`.
    pub quality: String,
    /// Age of basis in days, if known.
    pub age_days: Option<i64>,
    /// How the basis was selected, e.g. `best_usable`, `override`.
    pub selector: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
// Mirrors the JSON schema fact-for-fact; the bools are independent facts,
// not a state machine, so they are not folded into an enum.
#[allow(clippy::struct_excessive_bools)]
/// One pool candidate with every resolved fact eligibility and
/// evaluation need. Ineligible candidates stay in the pool.
pub struct Candidate {
    /// Canonical exercise id; history keys off it.
    pub exercise_id: String,
    /// Taxonomy movement pattern; `None` when unclassified (neutral, not permitted
    /// by default: eligibility decides).
    pub pattern: Option<String>,
    /// Coarse pattern family from the pattern registry, if known.
    pub family: Option<String>,
    /// Weekly volume-ledger group this exercise's sets count towards, if any.
    pub volume_group: Option<String>,
    /// Primary muscles; feeds complementarity/redundancy.
    pub primary_muscles: Vec<String>,
    /// Taxonomy main-lift flag.
    pub main_lift: bool,
    /// Taxonomy primary-compound flag.
    pub primary_compound: bool,
    /// External load can be prescribed.
    pub loadable: bool,
    /// Scheme reps are seconds.
    pub time_based: bool,
    /// Base spinal cost of one exposure. `None` = unknown, never zero-cost.
    /// Note: the Python weekly rule scales cost by exposure sets; how the
    /// Rust search accounts session spinal cost against the cap is a P1
    /// modelling decision, recorded in `rust/README.md`.
    pub spinal_cost: Option<f64>,
    /// Ordinal tax, or `None` unrated (never assumed cheap).
    pub selection_tax: Option<SelectionTax>,
    /// Demand level per dimension (`axial_spinal`, `trunk_stability`,
    /// `technical`, `local_muscular`, ...). Unrated dimensions are `Unknown`.
    pub demands: BTreeMap<String, DemandLevel>,
    /// Dwell counter: completions since this exercise last rotated out.
    pub dwell_count: u32,
    /// Most recent date this exercise was chosen/performed, if known.
    pub last_choice_date: Option<String>,
    pub suitability: Option<Suitability>,
    /// Hard constraint veto from stored athlete constraints.
    pub vetoed: bool,
    pub veto_reason: Option<String>,
    /// Excluded by an active injury link (hard exclusion, not a preference).
    pub injury_excluded: bool,
    /// The candidate's pattern is disabled in the pattern registry.
    pub pattern_disabled: bool,
    pub e1rm_basis: Option<E1rmBasis>,
    /// Equipment load increment in kg, if loadable/known.
    pub load_increment_kg: Option<f64>,
    /// Equipment label, if the exporter knows it. Currently always `None`:
    /// the taxonomy carries no equipment field (documented stub).
    pub equipment: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Whether a top-set structure is off, preferred or required.
pub enum TopSetIntent {
    Off,
    Preferred,
    Required,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Constraints {
    /// Volume-ledger pattern keys that must be covered by distinct slots.
    pub required_patterns: Vec<String>,
    /// Weekly spinal constraint.
    pub spinal: SpinalConstraint,
    /// Weekly volume constraint.
    pub volume: VolumeConstraint,
    /// Planned session-time target in minutes, if one is set.
    pub time_target_minutes: Option<u32>,
    /// Top-set constraint.
    pub top_set: TopSetConstraint,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Weekly spinal cap and cost already spent (hard veto).
pub struct SpinalConstraint {
    /// Weekly spinal cap.
    pub cap: f64,
    /// Cost already spent this week before this session (authoritative rule output).
    pub spent: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Weekly volume target/done for one ledger group.
pub struct VolumeGroupConstraint {
    /// Ledger group id.
    pub group: String,
    /// Weekly target sets.
    pub target_sets: f64,
    /// Sets already done this week before this session.
    pub done_sets: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Volume band the session should land inside.
pub struct VolumeConstraint {
    /// Per-group targets.
    pub groups: Vec<VolumeGroupConstraint>,
    /// Total weekly band (sum over groups) the session should land inside.
    pub band_low_total_sets: f64,
    /// Total band high.
    pub band_high_total_sets: f64,
    /// Band tolerance fraction, e.g. 0.10.
    pub tolerance: f64,
    /// Minimum per-group band half-width, in sets.
    pub band_min_sets: f64,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Top-set intent and back-off parameters.
pub struct TopSetConstraint {
    /// Top-set intent.
    pub intent: TopSetIntent,
    /// Back-off load as a fraction of the top-set load, e.g. 0.85.
    pub backoff_percent: f64,
    /// Ceiling for the top-set RIR.
    pub fallback_above_rir: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Algorithm settings. Only criterion order is configurable
/// policy; hierarchy and class values are code.
pub struct Settings {
    /// Dwell settings.
    pub dwell: DwellSettings,
    /// Search safety valve: maximum search nodes before the search stops and
    /// reports `budget_bound` in diagnostics.
    pub node_budget: u64,
    /// Role-quality criterion order per role. The hierarchy and class values
    /// are code (typed quality key), only this order is configurable.
    pub role_quality_criteria: RoleQualityCriteria,
    /// Eligibility settings.
    pub eligibility: EligibilitySettings,
    /// Soft injury-preference settings.
    pub injury_preference: InjuryPreferenceSettings,
    /// Warm-up settings.
    pub warmup: WarmupSettings,
    /// Time-estimate settings.
    pub time: TimeSettings,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Dwell cap, weighting and optional test seed.
pub struct DwellSettings {
    /// Cap: candidates at or above this dwell count rotate out (unless all are).
    pub target: u32,
    /// Weighting scale for the dwell draw (`tau` in the Python factor).
    pub tau: f64,
    /// Exploration probability carried over from the Python draw.
    pub probability: f64,
    /// Optional seed pinning the dwell draw, for tests. Absent = free draw;
    /// reproducibility from input is not required.
    pub seed: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Criterion comparison order per role.
pub struct RoleQualityCriteria {
    /// Main-role criteria in comparison order.
    pub main: Vec<String>,
    /// Secondary-role criteria in comparison order.
    pub secondary: Vec<String>,
    /// Accessory-role criteria in comparison order.
    pub accessory: Vec<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// What an unrated candidate means for eligibility.
pub enum UnratedMode {
    /// Unrated candidates are suggestion-only (not automatically assignable).
    Confirm,
    /// Unrated candidates are excluded.
    Exclude,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Which suitability facts hard-block assignment.
pub struct EligibilitySettings {
    /// `can_do=false` hard-excludes.
    pub require_can_do: bool,
    /// Meaning of unrated candidates.
    pub unrated_mode: UnratedMode,
    /// `will_do=false` blocks.
    pub will_do_blocks: bool,
    /// `feels_bad=true` blocks.
    pub feels_bad_blocks: bool,
}

/// Soft injury preference: a penalty on regional loading, never a filter.
/// Weights are present only when the preference is enabled.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Soft regional-loading penalty; never a filter.
pub struct InjuryPreferenceSettings {
    /// Whether this feature is enabled.
    pub enabled: bool,
    /// Regions with an active reading for this date.
    pub active_regions: Vec<String>,
    /// Demand level -> risk value (`high`/`moderate`/`low`/`unknown`).
    pub level_values: BTreeMap<String, f64>,
    /// Region -> demand dimension -> weight.
    pub region_weights: BTreeMap<String, BTreeMap<String, f64>>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Warm-up ramp generation settings (P2).
pub struct WarmupSettings {
    /// Whether this feature is enabled.
    pub enabled: bool,
    /// Ramp fractions of the heaviest working load, e.g. [0.5, 0.7, 0.85].
    pub percents: Vec<f64>,
    /// Reps per ramp rung, parallel to `percents`.
    pub reps: Vec<u32>,
    /// Bar-only rung load.
    pub bar_kg: f64,
    /// Bar-only rung reps.
    pub bar_reps: u32,
    /// Restrict ramps to essential slots.
    pub apply_to_essential: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Time-estimate constants (P2).
pub struct TimeSettings {
    /// Assumed execution seconds per working set.
    pub set_seconds: f64,
    /// Flat warm-up allowance in the time estimate, in minutes.
    pub warmup_estimate_minutes: f64,
}

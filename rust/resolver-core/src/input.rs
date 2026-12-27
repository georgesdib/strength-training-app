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

/// The only input schema version this build understands. Mechanism,
/// not policy: it names the wire format; unknown versions are
/// rejected, never guessed.
pub const SUPPORTED_SCHEMA_VERSION: u32 = 5;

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
    /// Session-level modifier inputs the core owns (flare only, schema
    /// v4: readiness is retired (DEC-READINESS-25) and
    /// deload/taper/per-lift adjustment are adapter-owned — see
    /// `rust/README.md` modifier ownership). `None` is unknown and
    /// neutral, never assumed favourable; it is named in diagnostics.
    pub modifiers: ModifierInputs,
    /// Algorithm settings, all supplied: criterion order, role-quality
    /// thresholds/classes, modifier constants. The hierarchy shape is
    /// code; every number that can move a comparison is in the document.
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
    /// of the same type, with the taxonomy facts specificity needs, if known.
    /// `None` is neutral (the supplied specificity missing class),
    /// never a deficit.
    pub previous_choice: Option<PreviousChoice>,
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

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// The previous performed choice for a slot, resolved to the facts the
/// main-lift specificity class compares against (same lift, same
/// lift-group family, same pattern, another permitted pattern). Carrying
/// the facts, not just the id, keeps the core free of taxonomy lookups:
/// a previous exercise outside today's pool still classifies correctly.
pub struct PreviousChoice {
    /// Canonical exercise id actually performed.
    pub exercise_id: String,
    /// Its taxonomy pattern, if classified.
    pub pattern: Option<String>,
    /// Its coarse registry pattern family, if known.
    pub family: Option<String>,
    /// Its lift-group family (`summary.LIFT_GROUPS` label), if grouped.
    pub lift_group_family: Option<String>,
    /// Its materialised volume-target key, if it has a pattern.
    pub volume_target_key: Option<String>,
    /// Its primary muscles.
    pub primary_muscles: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Exposure inputs for a main-lift candidate: the facts the exposure
/// class (heavy band + e1RM quality/age) is computed from. Supplied
/// precomputed by the exporter; `None` fields are unknown and neutral.
pub struct ExposureInputs {
    /// Planned working intensity as a fraction of e1RM, if estimable.
    /// The exporter estimates it from the slot scheme (Epley ratio at
    /// `reps_low`/`rir_low`) when an e1RM basis exists; it is not a load.
    pub intensity: Option<f64>,
    /// e1RM basis quality label, e.g. `ok`; `None` unknown.
    pub e1rm_quality: Option<String>,
    /// e1RM basis age in days; `None` unknown.
    pub e1rm_age_days: Option<i64>,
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
    /// Lift-group family (`summary.LIFT_GROUPS` label), if grouped. This
    /// is the family specificity/complementarity/redundancy/coverage
    /// compare; the registry `family` above is coarser and is not a
    /// substitute for it.
    pub lift_group_family: Option<String>,
    /// Materialised volume-target key (`volume_target_key(pattern)`):
    /// the weekly ledger group this exercise's sets count towards, and
    /// the key required-pattern coverage matches. `None` when the
    /// candidate has no pattern; its sets then count towards no group.
    pub volume_target_key: Option<String>,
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
    /// Spinal cost of one exposure, in the per-exposure units of P1
    /// decision 1 (option B): the base cost, summed once per distinct
    /// exercise chosen in the session, with no set-count or intensity
    /// scaling. `Some(0.0)` means known not to count towards the cap
    /// (not a high-fatigue-spinal exercise, or an excluded pattern);
    /// `None` means it counts but the base cost is unknown, which is
    /// never treated as zero: such a candidate cannot prove spinal
    /// feasibility and is pruned by the search.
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
    /// Provisional ordinal stimulus rating, 1 (low) to 3 (high), derived
    /// by the exporter from the `local_muscular` demand profile and the
    /// compound flags. `None` = unrated, neutral in stimulus-to-fatigue.
    pub stimulus_rating: Option<u8>,
    /// Exposure inputs; supplied for main-slot candidates, `None`
    /// elsewhere (the exposure class only applies to the main role).
    pub exposure: Option<ExposureInputs>,
    /// Supplied top-set fact for a main candidate: would a top-set
    /// structure apply if this candidate filled the main slot, on the
    /// exported facts (eligible lift, essential RIR scheme, at least two
    /// sets, usable e1RM basis)? `None` = not a main candidate or
    /// unknown, which is neutral for top-set intent. Session blockers
    /// are not reflected in this supplied fact; the core applies
    /// `constraints.top_set.blockers` itself.
    pub top_set_would_apply: Option<bool>,
    /// Active injury regions this exercise is linked to. The soft
    /// injury-preference load only counts linked exercises; an empty
    /// list means no active region loads it. Never a filter: hard
    /// injury exclusion is `injury_excluded` above.
    pub injury_regions: Vec<String>,
    /// Continuity anchor: gap since this exercise was last performed and
    /// the load/e1RM actually achieved then, if known. Feeds the clean
    /// continuity modifier; `None` is neutral, never a fresh-start guess.
    pub continuity: Option<ContinuityAnchor>,
    /// The injury-preference safety override selected this candidate as a
    /// lower-load primary lift. When true and top-set structure cannot
    /// apply, the outcome is fallback/`safety_override` under either
    /// intent: safety outranks optional structure.
    pub top_set_safety_override: bool,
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
    /// Cost already spent this week before this session, converted by
    /// the exporter to the same per-exposure units as candidate
    /// `spinal_cost` (option B): one base cost per distinct
    /// (session, exercise) exposure already performed this week, with
    /// no set-count or intensity factor. This deliberately differs
    /// from a scaled weekly total (see AS-IMPLEMENTED volume ledger).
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
    /// Resolved top-set RIR for the main scheme/competition window
    /// (competition peak resolves to 1 in the exporter), before the
    /// fallback cap in core.
    pub top_rir: u32,
    /// Session blockers that prevent top-set structure, resolved by the
    /// exporter/adapter (deload, competition taper, flare). These only
    /// withhold structure in core; the deload load/set reduction itself
    /// is adapter-owned and runs after conversion.
    pub blockers: TopSetBlockers,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Session facts that block top-set structure. All false/zero = no blocker.
// Independent facts, not a state machine (same rationale as Candidate).
#[allow(clippy::struct_excessive_bools)]
pub struct TopSetBlockers {
    pub deload: bool,
    pub taper: bool,
    pub flare: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Session-level modifier inputs the core owns. Unknown (`None`) is
/// neutral. Deload, taper and per-lift adjustment deliberately have no
/// field here: the adapter owns them (deload/per-lift reducers run after
/// conversion; taper only blocks top-set structure), so a core load
/// multiplier for any of them would double-apply or invent policy.
pub struct ModifierInputs {
    /// Symptom flare level 0..=3, if a reading exists.
    pub flare_level: Option<u8>,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Last-performance anchor for the continuity modifier.
pub struct ContinuityAnchor {
    pub gap_days: Option<u32>,
    pub anchor_load_kg: Option<f64>,
    pub anchor_e1rm_kg: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Algorithm settings. Hierarchy shape is code; thresholds, class
/// values and constants are supplied (schema v5: role-quality settings
/// exported from `resolver-role-quality.v1.yaml`, so a config edit
/// moves this comparison; YAML is authoritative).
pub struct Settings {
    /// Dwell settings.
    pub dwell: DwellSettings,
    /// Search safety valve: maximum search nodes before the search stops and
    /// reports `budget_bound` in diagnostics.
    pub node_budget: u64,
    /// Role-quality policy: role priority, criterion order, thresholds
    /// and ordinal class values, all supplied.
    pub role_quality: RoleQualitySettings,
    /// Eligibility settings.
    pub eligibility: EligibilitySettings,
    /// Soft injury-preference settings.
    pub injury_preference: InjuryPreferenceSettings,
    /// Warm-up settings.
    pub warmup: WarmupSettings,
    /// Time-estimate settings.
    pub time: TimeSettings,
    /// Modifier policy constants, supplied — core owns arithmetic only.
    pub modifiers: ModifierSettings,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Clean modifier policy constants (P2). Every number that can move a
/// load is here, supplied in the document, never buried in core code.
pub struct ModifierSettings {
    /// Full-flare (level >= 2) multiplier for main/spinal-loading lifts.
    pub flare_load_multiplier: f64,
    pub flare_rir_floor: u32,
    pub mild_flare_rir_floor: u32,
    pub continuity_medium_gap_days: u32,
    pub continuity_long_gap_days: u32,
    pub continuity_medium_multiplier: f64,
    pub continuity_long_multiplier: f64,
    pub continuity_rir_bump: u32,
    /// After a medium/long gap, adjusted e1RM may not exceed the anchor
    /// e1RM by more than this fraction.
    pub continuity_anchor_max_excess: f64,
    /// Hard bounds on the combined modifier factor, whatever stacks.
    pub min_factor: f64,
    pub max_factor: f64,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Dwell cap, weighting and optional test seed.
pub struct DwellSettings {
    /// Cap: candidates at or above this dwell count rotate out (unless all are).
    pub target: u32,
    /// Bounded-factor scale: weight is
    /// `exploration_floor + 1 - exp(-count/tau)`.
    pub tau: f64,
    /// Weight floor so a zero-dwell candidate stays reachable.
    /// Supplied from `resolver.dwell.exploration_floor` YAML; distinct
    /// from `probability` (last-choice fold).
    pub exploration_floor: f64,
    /// Last-choice fold: the last choice's weight is multiplied by
    /// `1 - probability`.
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

/// One ordinal class scale: named class values plus the neutral
/// (missing-data) value. Supplied, never compiled in.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClassScale {
    /// Class name -> ordinal value, higher is better.
    pub classes: BTreeMap<String, i32>,
    /// Missing-data class: neutral, never optimistic.
    pub missing: i32,
    /// Volume scales only: deficit-fill tolerance fraction.
    #[serde(default)]
    pub tolerance: f64,
}

impl ClassScale {
    /// Class value for `name`, or the neutral missing value.
    #[must_use]
    pub fn value(&self, name: &str) -> i32 {
        self.classes.get(name).copied().unwrap_or(self.missing)
    }

    /// Highest class on the scale (search bound).
    #[must_use]
    pub fn max(&self) -> i32 {
        self.classes
            .values()
            .copied()
            .chain([self.missing])
            .max()
            .unwrap_or(self.missing)
    }
}

/// Exposure band thresholds and classes (main role).
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExposureSettings {
    /// Heavy-band intensity fraction of e1RM.
    pub heavy_band: f64,
    /// e1RM age (days) for full credit with `ok` quality.
    pub e1rm_full_days: i64,
    /// e1RM age (days) for partial credit.
    pub e1rm_partial_days: i64,
    /// Class: heavy with full quality/age.
    pub full: i32,
    /// Class: heavy with partial age.
    pub partial: i32,
    /// Class: below the heavy band (or stale).
    pub below_band: i32,
    /// Class: missing inputs (partial reading, never full credit).
    pub missing: i32,
}

/// Suitability classes (main role); filters stay eligibility's job.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SuitabilityClasses {
    pub explicit_positive: i32,
    pub unrated: i32,
    pub eligible_with_caution: i32,
}

/// Mandatory selection-tax axes per slot essentiality.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TaxMandatoryAxes {
    pub essential: Vec<String>,
    pub accessory: Vec<String>,
}

/// Role-quality policy exported from `resolver-role-quality.v1.yaml`
/// (schema v5, issue #88): before this, thresholds/classes were
/// compiled constants and a config edit silently did not move Rust.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RoleQualitySettings {
    /// Role comparison order, e.g. `["main", "secondary", "accessory"]`.
    pub role_priority: Vec<String>,
    /// Criterion order per role.
    pub criteria: RoleQualityCriteria,
    /// Specificity scale (`same_lift`/`same_lift_group`/`same_pattern`/
    /// `other_permitted_pattern` + missing).
    pub specificity: ClassScale,
    /// Exposure band settings.
    pub exposure: ExposureSettings,
    /// Suitability classes.
    pub suitability: SuitabilityClasses,
    /// Complementarity scale (`same_pattern`/`same_family`/`complementary`).
    pub complementarity: ClassScale,
    /// Volume-usefulness scale + tolerance.
    pub volume_usefulness: ClassScale,
    /// Redundancy scale (`duplicate`/`partial_overlap`/`complementary`).
    pub redundancy: ClassScale,
    /// Coverage scale (`uncovered`/`covered`).
    pub coverage: ClassScale,
    /// Productive-volume scale + tolerance.
    pub productive_volume: ClassScale,
    /// Stimulus-to-fatigue matrix scale (`high_low` .. `low_high`).
    pub stimulus_to_fatigue: ClassScale,
    /// Mandatory tax axes for the fatigue side of the matrix.
    pub tax_mandatory_axes: TaxMandatoryAxes,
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
    /// Governs unrated candidates only: when true they are not
    /// assignable; when false they are deliberately assignable. A
    /// rated `can_do=false` always hard-excludes.
    pub require_can_do: bool,
    /// Meaning of unrated candidates.
    pub unrated_mode: UnratedMode,
    /// `will_do=false` is suggestion-only (true) or hidden (false);
    /// neither is assignable in the core.
    pub will_do_blocks: bool,
    /// `feels_bad=true` is suggestion-only (true) or hidden (false);
    /// neither is assignable in the core.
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
/// Time-estimate constants (used by the P1 time-over component).
pub struct TimeSettings {
    /// Assumed execution seconds per working set.
    pub set_seconds: f64,
    /// Flat warm-up allowance in the time estimate, in minutes.
    /// Retained for the P1 search-time component; the P2 output estimate
    /// counts actual warm-up sets at `warmup_set_seconds`.
    pub warmup_estimate_minutes: f64,
    /// Assumed seconds per warm-up set in the P2 time estimate.
    pub warmup_set_seconds: f64,
}

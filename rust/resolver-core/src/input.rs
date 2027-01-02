//! Input document: raw dated facts and resolved policy.
//!
//! The adapter extracts bounded raw records and resolves template,
//! catalogue, taxonomy, settings and YAML policy into this document;
//! the core's `prepare` pass derives the policy facts it owns
//! (calendar/DUP/competition, schema v18; safety, schema v19;
//! training history, schema v21, with the adapter-supplied dwell counter
//! and volume history at schema v22, deload trigger/scope at
//! schema v23, and the explicit accessory-only minimum shape at
//! schema v24). The
//! core never reads YAML, SQLite or the clock. Missing data is
//! explicit (`None` / `Unknown`), never an optimistic default.
//!
//! Non-determinism is acceptable (owner decision, issue #80): no field here
//! promises that the same input yields the same output. `settings.dwell.seed`
//! is optional and exists so tests (and anyone who wants it) can pin the
//! dwell draw; when absent the implementation may draw freely.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::rir::WorkingRir;
use crate::vbt::VbtCalibrationOut;

/// The only input schema version this build understands. Mechanism,
/// not policy: it names the wire format; unknown versions are
/// rejected, never guessed.
pub const SUPPORTED_SCHEMA_VERSION: u32 = 34;

/// Top of the agreed symptom scale (0..=3, DEC-SYMPTOM-02). The
/// scale's definition, not a policy threshold: validation rejects
/// readings off the scale, and the mild/full boundary itself is
/// supplied policy (`safety.flare_policy`), never compiled in.
pub const MAX_FLARE_LEVEL: u8 = 3;

/// Narrow VBT calibration input (schema v27).
///
/// Read-only status surfaces need the VBT target ladder, not slots,
/// safety, volume, deload or session-fit facts. This document carries
/// only the raw VBT rows and the policies the calibration reads, so
/// the core can calibrate without preparing a full resolver request.
/// It is a schema-v27 wire document like [`ResolverInput`], with its
/// own type and validation.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VbtInput {
    /// Schema version of this document. Unknown versions are rejected, not guessed.
    pub schema_version: u32,
    /// Session date the calibration is evaluated for.
    pub session: VbtSession,
    /// VBT rows and the policy the calibration reads.
    pub history: VbtHistoryInput,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Session date for a narrow VBT calibration request.
pub struct VbtSession {
    /// ISO date the calibration is evaluated for.
    pub date: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// The bounded VBT history and policy the target ladder reads.
///
/// `vbt_sets` is the same velocity-bearing family-set frame the full
/// `history.vbt_sets` carries (full relevant history, not a date-bounded
/// context frame). `e1rm_applicable` and `e1rm_policy` are the load-filter
/// inputs; no other history derivation is needed.
pub struct VbtHistoryInput {
    /// Whether an e1RM is meaningful per exercise appearing in `vbt_sets`.
    pub e1rm_applicable: BTreeMap<String, bool>,
    /// e1RM policy the warm-up-range load filter judges from.
    pub e1rm_policy: E1rmPolicy,
    /// VBT calibration policy (profile/YAML `vbt.*`, resolved).
    pub vbt_policy: VbtPolicy,
    /// Velocity-bearing working sets of every VBT-family exercise.
    pub vbt_sets: Vec<HistorySet>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One session to resolve: raw facts and resolved policy.
pub struct ResolverInput {
    /// Schema version of this document. Unknown versions are rejected, not guessed.
    pub schema_version: u32,
    /// Which session is being resolved.
    pub session: Session,
    /// Raw calendar facts the core derives the block week and competition
    /// window from (schema v18, issue #98 PR 1).
    pub calendar: CalendarInput,
    /// Slots in template order. Candidate pools are in catalogue order.
    pub slots: Vec<SlotInput>,
    /// Exactly one alternative slot per group is emitted. Required
    /// (schema v10): an absent field is malformed, never a default
    /// empty list the exporter forgot to stamp.
    pub choose_one_groups: Vec<ChooseOneGroup>,
    /// Hard constraints and targets for this session/week.
    pub constraints: Constraints,
    /// Session-level modifier inputs the core owns (flare only:
    /// readiness is retired (DEC-READINESS-25) and taper only blocks
    /// top-set structure — see `rust/README.md` modifier ownership).
    /// `None` is unknown and neutral, never assumed favourable; it is
    /// named in diagnostics.
    pub modifiers: ModifierInputs,
    /// Raw safety rows and resolved safety policy (schema v19,
    /// issue #98 PR 2): symptom, suitability and constraint records
    /// plus injury-region, pattern, flare and load-ceiling policy.
    /// The core derives every safety fact from these in `prepare`.
    pub safety: SafetyInput,
    /// Raw training-history rows and resolved history policy
    /// (schema v21, issue #98 PR 3): bounded set/day/override
    /// records per derivation plus the YAML policy each derivation
    /// judges from. The core consumes the supplied dwell counter
    /// (`history.dwell_counts`, schema v22) and derives the last-used
    /// date, the e1RM basis and decay, load facts, per-lift
    /// components and the continuity calibration in `prepare`.
    pub history: HistoryInput,
    /// Raw volume-history rows and resolved volume policy
    /// (schema v22, issue #98 PR 4): declared breaks, applied
    /// deload dates, current-week exemptions, the taxonomy
    /// projection and volume/budget/exposure/spinal policy. The
    /// core derives the weekly volume target/done/band, under-MEV
    /// landmark facts, exposure/MRV/spinal trim facts and scaled
    /// spinal spent from `history.continuity_sets` plus this block
    /// in `prepare`; no set rows are repeated here.
    pub volume: VolumeInput,
    /// DUP (weekly undulation) policy and raw calendar inputs; the core
    /// derives the cycle week, plan and per-slot scheme (schema v18,
    /// issue #98 PR 1).
    pub undulation: UndulationInput,
    /// Under-MEV accessory progression policy (schema v6, issue
    /// #96; derivation schema v22, issue #98 PR 4): supplied
    /// enablement/dose only; landmark groups are core-derived.
    /// The core owns the obligation to add the set (or record why
    /// it cannot).
    pub under_mev: UnderMevInput,
    /// Raw deload schedule/ledger facts and resolved trigger policy
    /// (schema v23, issue #98 PR 5): declared breaks, postponement
    /// and owner-decision ledger rows, the issuance in hand and how
    /// this build presents the decision. The core derives the due
    /// scheduled event, the acceptance overlay, the reactive spinal
    /// and local triggers, precedence and scope in `prepare`, then
    /// owns the arithmetic. No applied/suggestion decision is on
    /// the wire; ledger writes and human copy stay adapter-side.
    pub deload: DeloadInput,
    /// Core-derived live back-flare facts, filled by `prepare` from
    /// the raw symptom rows and flare policy (schema v19, issue
    /// #98 PR 2); not on the wire. `None` when no dated flare is
    /// recorded (unknown and settled are both neutral here —
    /// neither holds effort nor caps dose; the distinction lives
    /// in the derived modifier flare reading).
    #[serde(skip)]
    pub back_flare: Option<BackFlareFacts>,
    /// One-directional volume/safety trim policy (schema v8, issue
    /// #96 PR B; history derivation schema v22, issue #98 PR 4):
    /// supplied opt-ins/guardrails/caps; exposure, MRV-prior and
    /// spinal-prior facts are core-derived. The core owns removing
    /// the sets/exposures from the winning assignment.
    pub trims: TrimFacts,
    /// Technique-throttle / minimum-session / time-fit facts
    /// (schema v9, issue #96 PR C): the user-declared technique
    /// request, the minimum-session request, the required session
    /// time target and the YAML constants all three stages judge
    /// from, resolved adapter-side. The core owns the arithmetic
    /// and the notes/warnings outcomes; no adapter reduction runs
    /// flag-on. Always present, requested or not, so a missing
    /// YAML key fails the export instead of hiding behind an
    /// unrequested stage.
    pub session_fit: SessionFitFacts,
    /// Algorithm settings, all supplied: criterion order, role-quality
    /// thresholds/classes, modifier constants. The hierarchy shape is
    /// code; every number that can move a comparison is in the document.
    pub settings: Settings,
    /// Accessory-only pool facts (schema v30, issue #157 B1), present
    /// exactly when `session_fit.minimum.accessories_only` is set:
    /// `slots` is then the whole pool and the core picks from it.
    pub accessory_shape: Option<AccessoryShapeFacts>,
    /// Core-derived shape, filled by `prepare`; not on the wire.
    #[serde(skip)]
    pub resolved_accessory_shape: Option<crate::accessory_shape::ResolvedAccessoryShape>,
    /// Core-derived DUP session facts, filled by `derive::prepare`;
    /// not on the wire.
    #[serde(skip)]
    pub resolved_undulation: Option<UndulationFacts>,
    /// Core-derived VBT target calibration, filled by history
    /// preparation and returned to the adapter; not on the wire.
    #[serde(skip)]
    pub derived_vbt: Option<VbtCalibrationOut>,
    /// Optional load-catalogue request (schema v26, issue #137):
    /// the all-taxonomy static facts the catalogue derivation
    /// needs, present only on iOS plan issuance. The subdocument
    /// is carried undecoded (`serde_json::Value`) and decoded
    /// independently by the catalogue pass, so a malformed or
    /// unavailable catalogue can never fail an otherwise valid
    /// plan (best effort): the plan resolves and the catalogue
    /// is omitted with a typed error. Absent/`None` pays no
    /// catalogue cost (web, preview and what-if builds).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub catalogue: Option<serde_json::Value>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Session identity. A label for the document; core reads no clock.
pub struct Session {
    /// ISO date, `YYYY-MM-DD`.
    pub date: String,
    /// Session type id, e.g. `squat`, `hinge`, `bench_squat`, `bench_hinge`.
    /// A label: the core never parses session-type vocabulary.
    pub session_type: String,
    /// YAML-authoritative hinge-day flag per session type; the core derives
    /// `hinge_day` from this mapping (schema v18, issue #98 PR 1).
    pub hinge_day_by_type: BTreeMap<String, bool>,
    /// Whether this is a hinge day for the minimum-session
    /// executability gate (direct-erector work refused, PRG-SCHED-001),
    /// derived by the core in `derive::prepare`; not on the wire.
    #[serde(skip)]
    pub hinge_day: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Raw calendar facts, as of the session date. The core derives the block
/// week and the competition window from these (schema v18, issue #98 PR 1).
pub struct CalendarInput {
    /// Declared block anchor (`block_start_date`), if any.
    pub block_start_date: Option<String>,
    /// Most recent non-voided session date strictly before this session.
    pub last_session_date: Option<String>,
    /// Non-voided session dates in the block window, ascending.
    pub session_dates: Vec<String>,
    /// Effective dates of measured test overrides in the block window.
    pub measured_override_dates: Vec<String>,
    /// Active declared break intervals (cancelled breaks already removed),
    /// intersecting the block window.
    pub break_intervals: Vec<BreakIntervalInput>,
    /// Declared competition date, if any.
    pub competition_date: Option<String>,
    /// Long-break threshold that steps the block week back one stage
    /// (thresholds YAML continuity long gap, supplied).
    pub long_gap_days: u32,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One active declared break interval; ISO weeks it touches are not trained.
pub struct BreakIntervalInput {
    pub starts_on: String,
    pub ends_on: String,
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

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One set group to keep: its sets, reps and base RIR, without a load.
pub struct GroupShape {
    /// Working sets.
    pub sets: u32,
    /// Rep range low.
    pub reps_low: u32,
    /// Rep range high.
    pub reps_high: u32,
    /// RIR target.
    pub rir: Option<WorkingRir>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One template slot with its finite explicit candidate pool.
pub struct SlotInput {
    /// Set-group shape of the plan item a swap replaces, on a
    /// forced slot only. The core solves a load per group.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub group_shape: Vec<GroupShape>,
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
    /// Whether this slot may take top-set structure and main-candidate
    /// exposure inputs; false for forced amendment slots. The core still
    /// owns the eligibility decision (schema v18, issue #98 PR 1).
    pub allow_top_set: bool,
    /// Template flare override for this slot (`hold_effort` /
    /// `erector_dose`), or `None` for the derived treatment. Raw
    /// template structure; the core resolves the per-candidate
    /// back-flare policy from it (schema v19, issue #98 PR 2).
    pub flare_override: Option<FlareOverride>,
    /// Resolved DUP scheme for this slot (schema v6), or `None` when
    /// DUP does not apply. Filled by `derive::prepare` from the raw
    /// undulation policy/calendar; not on the wire.
    #[serde(skip)]
    pub dup: Option<DupSlot>,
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
/// pattern, another permitted pattern). Carrying
/// the facts, not just the id, keeps the core free of taxonomy lookups:
/// a previous exercise outside today's pool still classifies correctly.
pub struct PreviousChoice {
    /// Canonical exercise id actually performed.
    pub exercise_id: String,
    /// Its taxonomy pattern, if classified.
    pub pattern: Option<String>,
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
    /// e1RM basis quality; `None` unknown.
    pub e1rm_quality: Option<E1rmQuality>,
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
    /// Working RIR target range (schema v11 typed: 0..=5 on
    /// the wire as plain integers; a warm-up is never a scheme
    /// target, DEC-RIR-01). `None` for power / quality-stop
    /// work with no RIR target.
    pub rir_low: Option<WorkingRir>,
    pub rir_high: Option<WorkingRir>,
    /// Rest between sets; feeds time estimate.
    pub rest_seconds: Option<u32>,
    /// Load derivation for this slot.
    pub load_source: LoadSource,
    /// Power scheme: intent/quality, not a load target.
    pub power: bool,
    /// Stop rule for power work instead of an RIR target, when configured.
    pub quality_stop: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Session DUP facts: the cycle week and the layer->scheme plan the
/// adapter resolved from the YAML cycle + block anchor. The core
/// never reads the cycle or the anchor; it reports these back in
/// diagnostics so the documented note needs no second resolution.
pub struct UndulationFacts {
    /// Position in the DUP cycle, 1-based.
    pub cycle_week: u32,
    /// Layer -> scheme plan in configured order (order is part of
    /// documented note shape: the DUP week warning lists layers as configured).
    pub plan: Vec<UndulationLayer>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One layer of the DUP plan.
pub struct UndulationLayer {
    /// Layer name (`main`/`accessory`).
    pub layer: String,
    /// Scheme name configured for the layer this week.
    pub scheme_name: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Raw DUP policy/configuration; the core resolves the session plan, the
/// per-slot scheme and the top-set RIRs from it (schema v18, issue #98 PR 1).
pub struct UndulationInput {
    pub enabled: bool,
    pub cycle_weeks: u32,
    /// Configured cycle-week -> per-layer scheme plan entries, in YAML order.
    pub weeks: Vec<UndulationWeek>,
    /// Named schemes from `schemes.v1.yaml` (reps and exclusions).
    pub schemes: BTreeMap<String, SchemePolicy>,
    /// Schemes valid only on an essential/main-layer slot.
    pub main_only_schemes: Vec<String>,
    pub fallback_main: String,
    pub fallback_accessory: String,
    /// The scheme whose exclusion list carries the maximal-hinge override
    /// and warning.
    pub maximal_hinge_scheme: String,
    /// Profile-resolved `undulation.maximal_hinge_allowed`.
    pub maximal_hinge_allowed: bool,
    pub maximal_hinge_exercise_ids: Vec<String>,
    /// Taxonomy patterns warned on an essential lift under that scheme.
    pub hinge_warning_patterns: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One cycle week and its ordered layer->scheme plan.
pub struct UndulationWeek {
    pub week: u32,
    pub plan: Vec<UndulationLayer>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One named rep scheme's YAML policy facts.
pub struct SchemePolicy {
    pub reps_low: u32,
    pub reps_high: u32,
    pub exclude: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One slot's resolved DUP scheme. Sets/RIR/rest stay the slot
/// scheme's; DUP moves reps only. The fallback is the scheme the
/// Applicability rule substitutes when the plan scheme does
/// not apply to the chosen exercise (excluded, or a main-only scheme
/// on a non-essential slot — the adapter pre-resolves the latter, so
/// `scheme_name` here already reflects it; exclusion is the only
/// candidate-dependent branch left for the core).
pub struct DupSlot {
    /// Layer this slot undulates on (`main` if essential, else
    /// `accessory`), resolved adapter-side.
    pub layer: String,
    /// Plan scheme name for the layer.
    pub scheme_name: String,
    /// Plan scheme rep range.
    pub reps_low: u32,
    pub reps_high: u32,
    /// Fallback scheme name when the plan scheme is excluded for the
    /// chosen exercise.
    pub fallback_name: String,
    /// Fallback rep range.
    pub fallback_reps_low: u32,
    pub fallback_reps_high: u32,
    /// Exercises the plan scheme excludes (YAML scheme `exclude`).
    pub excluded_exercise_ids: Vec<String>,
    /// Excluded exercises the configured override re-allows (the
    /// maximal-hinge allowlist, YAML-owned); only honoured when the
    /// adapter resolved the override flag on.
    pub override_exercise_ids: Vec<String>,
    /// Exercises whose selection on the plan scheme must carry the
    /// maximal-hinge warning (DEC-RESOLVER-04), resolved adapter-side
    /// from scheme/essentiality/pattern so the core compiles in no
    /// scheme name or pattern vocabulary.
    pub warning_exercise_ids: Vec<String>,
    /// Resolved top-set RIR for the plan scheme (main layer), or
    /// `None` when the configured RIR is above the fallback ceiling
    /// (top-set structure then withholds as outside policy, as
    /// RESOLVER-ALGORITHM.md). The top set must see the final scheme, so this
    /// travels per slot rather than as one session value.
    pub top_rir: Option<WorkingRir>,
    /// Resolved top-set RIR for the fallback scheme.
    pub fallback_top_rir: Option<WorkingRir>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Multi-week landmark status for one volume group, derived by
/// `prepare` over the configured under-MEV window (schema v22).
pub enum LandmarkStatus {
    Under,
    Within,
    High,
    Over,
    /// Too few observed training weeks (or a declared break reset
    /// the clock): no obligation on stale evidence.
    InsufficientTraining,
    /// No landmark configured for the group.
    Untargeted,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One landmark group's multi-week facts, derived by `prepare`
/// (schema v22) for every judged group, not only under ones, so
/// diagnostics reconstruct the whole decision; the obligation
/// applies to `under` groups only.
pub struct UnderMevGroup {
    /// Volume-target (landmark) group key.
    pub group: String,
    /// Minimum effective volume landmark, sets/week.
    pub mev: f64,
    /// Average weekly sets over the window (accounting as
    /// configured in the volume policy).
    pub average_sets: f64,
    /// Window length in weeks the average was judged over.
    pub weeks: u32,
    /// Judged status.
    pub status: LandmarkStatus,
    /// Active injury region whose direct links load this group:
    /// added volume is blocked (DEC-INJURY-12), never silently
    /// dropped. `None` = not injury-blocked.
    pub blocked_region: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Under-MEV progression inputs (schema v6, issue #96; group
/// derivation schema v22, issue #98 PR 4). Supplied numbers are
/// YAML-owned; a disabled feature still carries them so the
/// document states the configuration honestly.
pub struct UnderMevInput {
    /// Whether the progression is enabled (and landmarks exist).
    pub enabled: bool,
    /// Sets to add per under group, accessory first.
    pub add_sets: u32,
    /// Allow the main lift to take the set when no accessory can.
    pub allow_main_top_up: bool,
    /// Judged landmark groups in sorted group order, derived by
    /// `prepare` from the volume/safety blocks; not on the wire.
    #[serde(skip)]
    pub groups: Vec<UnderMevGroup>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Per-candidate injury-ceiling + per-lift facts (schema v7).
pub struct CandidateLoadAdjustment {
    /// Lowest active-region ceiling loading this exercise,
    /// derived by `prepare` from the raw symptom rows, injury
    /// link policy and supplied ceiling values (schema v19,
    /// issue #98 PR 2; 1.0 = no ceiling); not on the wire.
    #[serde(skip, default = "default_injury_ceiling")]
    pub injury_ceiling: f64,
    /// Per-lift performance component scores (0..1, neutral 0.5),
    /// keyed `e1rm`/`rir`/`vbt`; absent = component unavailable,
    /// never assumed favourable.
    #[serde(skip)]
    pub lift_components: BTreeMap<String, f64>,
    /// Working sets in the lift's last session (note provenance).
    #[serde(skip)]
    pub lift_n_sets: u32,
    /// Last session date for the lift, if any (note provenance).
    #[serde(skip)]
    pub lift_last_date: Option<String>,
}

fn default_injury_ceiling() -> f64 {
    1.0
}

fn default_decay_factor() -> f64 {
    1.0
}

impl Default for CandidateLoadAdjustment {
    fn default() -> Self {
        Self {
            injury_ceiling: 1.0,
            lift_components: BTreeMap::new(),
            lift_n_sets: 0,
            lift_last_date: None,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Deload raw facts and resolved policy (schema v23, issue
/// #98 PR 5).
///
/// The adapter supplies bounded raw records — declared breaks
/// that can shift or suppress the schedule, postponement and
/// owner-decision ledger rows at or before the session, the
/// issuance in hand — plus the full resolved trigger policy.
/// `prepare` derives the due scheduled occurrence, the owner
/// acceptance overlay, deferral presentability, the reactive
/// spinal/local triggers, precedence, scope and the structured
/// applied/suggestion outcomes into `derived`. The adapter
/// remains the only ledger writer and composes all human copy
/// from the structured outcome; a supplied applied/suggestion
/// decision is malformed input (unknown field), never a fact.
pub struct DeloadInput {
    /// Prescription arithmetic constants, exported from
    /// `deload.v1.yaml` `prescription` (profile-resolved); always
    /// present so the document states the configuration honestly.
    pub config: DeloadConfigFacts,
    /// Full resolved trigger policy (`deload.v1.yaml` plus
    /// profile overrides). Required and validated fail-fast in
    /// `prepare`; no threshold has a core-side default.
    pub policy: DeloadPolicy,
    /// Raw schedule/ledger rows and the presentation facts.
    pub schedule: DeloadSchedule,
    /// The decision an issued plan was prescribed under, supplied
    /// only when one of its items is changed (swap or addition).
    /// Requires `schedule.presentation: none`: nothing is derived
    /// beside it. It reduces load only, because the changed item's
    /// sets and RIR already carry the deload or are the athlete's.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub frozen_decision: Option<crate::deload::DeloadDecisionFacts>,
    /// Core-derived decision/suggestion/evaluation, filled by
    /// `prepare`; not on the wire.
    #[serde(skip)]
    pub derived: Option<crate::deload::DerivedDeload>,
    /// Core-set: the applied decision changes load only, never
    /// sets or RIR (a frozen decision, or the offline catalogue).
    #[serde(skip)]
    pub load_only: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Resolved deload trigger policy. Every value is supplied;
/// malformed policy (zero interval/threshold/lookback, empty
/// or duplicated scope confidences, out-of-range arithmetic)
/// is rejected in `prepare`, never defaulted.
pub struct DeloadPolicy {
    /// Master switch: off derives no scheduled/reactive/local
    /// decision or suggestion.
    pub enabled: bool,
    pub scheduled: ScheduledDeloadPolicy,
    pub reactive: ReactiveDeloadPolicy,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Scheduled-trigger policy. The schedule always anchors on
/// `calendar.block_start_date`; there is no anchor-free
/// schedule and no switch for one.
pub struct ScheduledDeloadPolicy {
    pub enabled: bool,
    /// Block length in weeks; the final week is the window.
    pub every_weeks: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Reactive-trigger policy: the spinal consecutive-week
/// threshold, the local consecutive-flare threshold and the
/// local scope policy.
pub struct ReactiveDeloadPolicy {
    pub enabled: bool,
    /// Consecutive ISO weeks over the spinal cap required.
    pub consecutive_weeks: u32,
    /// Consecutive flaring exposures required per region.
    pub consecutive_flares: u32,
    pub local: LocalDeloadPolicy,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Local (region-scoped) trigger policy.
pub struct LocalDeloadPolicy {
    pub enabled: bool,
    /// Whether athlete attribution may narrow the scope.
    pub scope: LocalDeloadScope,
    /// How far back a flaring exposure still counts, days.
    pub lookback_days: u32,
    /// Attribution confidences that may narrow the scope, in
    /// configured order; non-empty, distinct, from the stored
    /// vocabulary.
    pub scope_confidences: Vec<AttributionConfidence>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// How a local deload picks its items: `attributed` narrows to
/// the athlete's recorded lifts when usable, `mapped` keeps
/// the region map.
pub enum LocalDeloadScope {
    Attributed,
    Mapped,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Stored symptom-attribution confidence vocabulary. Which of
/// these may narrow a scope is supplied policy
/// (`policy.reactive.local.scope_confidences`).
pub enum AttributionConfidence {
    Possible,
    Likely,
    Strong,
}

impl AttributionConfidence {
    /// Wire name, for structured evidence rows.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Possible => "possible",
            Self::Likely => "likely",
            Self::Strong => "strong",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Raw deload schedule/ledger facts for one build.
///
/// Bounds: `breaks` carries every declared-break row that can
/// cover the session or shift the anchor (plus its cancellation
/// closure); `postponements` and `decisions` carry the ledger
/// rows recorded at or before the session date, in ledger
/// order. `presentation` and the pending-decision fields are
/// adapter facts about who asked and what the owner just
/// answered; they select composition, never a trigger.
pub struct DeloadSchedule {
    pub presentation: DeloadPresentation,
    /// Issuance in hand, if this build is one. Deferral
    /// presentability is judged against it.
    pub issuance_id: Option<String>,
    /// Owner answer recorded for this issuance before its
    /// ledger write lands; overlays the stored decision for
    /// `pending_event_id`.
    pub pending_owner_decision: Option<OwnerDecision>,
    pub pending_event_id: Option<String>,
    pub breaks: Vec<BreakRow>,
    pub postponements: Vec<PostponementRow>,
    pub decisions: Vec<ScheduledDecisionRow>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// How one build presents the deload decision. The trigger
/// and scope derivation is identical in every mode; the mode
/// selects which outcome applies or is suggested:
///
/// * `none`: no derivation (forced/catalogue builds);
/// * `issuance`: a real issuance — a pending deferred event is
///   included, an accepted scheduled event applies full and
///   overrides reactive, otherwise reactive applies and a
///   presentable scheduled event is suggested;
/// * `preview`: like `issuance` with no issuance in hand, so a
///   deferred event is still suggested;
/// * `forecast`: reactive applies; a scheduled event is only
///   suggested, and only while unanswered;
/// * `cli_confirmed`/`cli_unconfirmed`: the owner's explicit
///   choice for a due event; reactive still pre-empts and the
///   ledger is not consulted.
pub enum DeloadPresentation {
    None,
    Issuance,
    Preview,
    Forecast,
    CliConfirmed,
    CliUnconfirmed,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Owner answer to a scheduled event, as recorded in the
/// append-only decision ledger.
pub enum OwnerDecision {
    Accepted,
    Deferred,
    Dismissed,
}

impl OwnerDecision {
    /// Wire name, for structured outcome rows.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Accepted => "accepted",
            Self::Deferred => "deferred",
            Self::Dismissed => "dismissed",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One raw scheduled-deload postponement ledger row.
pub struct PostponementRow {
    pub postponement_id: u64,
    /// ISO date the postponement was recorded.
    pub recorded_on: String,
    /// ISO date the postponed window starts.
    pub postponed_until: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One raw scheduled-deload owner-decision ledger row. The
/// latest row for an event is its standing answer; a deferred
/// row with no later row for its event is a pending deferral.
pub struct ScheduledDecisionRow {
    pub decision_id: u64,
    pub event_id: String,
    pub schedule_anchor: String,
    pub window_starts_on: String,
    pub window_ends_on: String,
    pub decision: OwnerDecision,
    /// Recorded timestamp; its date is the decided-on date.
    pub decided_at: String,
    /// Issuance that consumed an unissued deferral, if any.
    pub consumed_by_issuance_id: Option<String>,
    /// Issuance the deferral covers (`unissued` before any
    /// issuance spends it); a later issuance asks again.
    pub reconsider_after_issuance_id: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Deload scope. `full` reduces every item; `local`/
/// `spinal_cost` only the named exercises. An unknown scope
/// is malformed input, never a string silently treated as
/// local. Automatic decisions are never `full`.
pub enum DeloadScope {
    Full,
    Local,
    SpinalCost,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// How a deload scope was derived (full decisions: `mapped`;
/// the spinal trigger: `spinal`).
pub enum DeloadScopeSource {
    Mapped,
    Attributed,
    Mixed,
    Spinal,
}

impl DeloadScopeSource {
    /// Wire name, for structured evidence rows.
    #[must_use]
    pub const fn as_str(self) -> &'static str {
        match self {
            Self::Mapped => "mapped",
            Self::Attributed => "attributed",
            Self::Mixed => "mixed",
            Self::Spinal => "spinal",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Deload prescription arithmetic (YAML `deload.prescription`).
pub struct DeloadConfigFacts {
    pub set_reduction: u32,
    pub minimum_sets: u32,
    pub include_essential: bool,
    pub load_multiplier: f64,
    pub rir_add: u32,
    /// Primary-compound RIR cap after the add.
    pub primary_rir_cap: WorkingRir,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Back-flare treatment resolved per candidate/slot (DEC-SPINE-07).
pub enum BackFlarePolicy {
    /// Untouched by the back-flare stage.
    #[default]
    None,
    /// Effort hold: RIR floored at the supplied flare floor.
    Hold,
    /// Direct-erector dose ceiling: sets/load capped (full flare).
    Dose,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Live back-flare facts, core-derived in `prepare` (schema
/// v19, issue #98 PR 2). Present only when a dated flare is
/// recorded; the RIR floors travel in `settings.modifiers` and
/// the dose constants in `safety.flare_policy` — no number or
/// level boundary is compiled in.
pub struct BackFlareFacts {
    /// Symptom level on the agreed scale, provenance for the
    /// note/warning; `severity` is derived from it in `prepare`.
    pub level: u8,
    /// Derived severity (`mild` | `full` here), judged in
    /// `prepare` against the supplied flare policy.
    pub severity: FlareSeverity,
    /// Date the reading was logged, for the note/warning/refs.
    pub on: Option<String>,
    /// Erector dose set ceiling (full flare).
    pub erector_sets: u32,
    /// Erector dose load ceiling: bodyweight, or an added-load
    /// ceiling in kg. Typed (schema v10) so bodyweight is never
    /// the float sentinel `0.0` a comparison must decode.
    pub erector_dose: DoseCeiling,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Flare severity, derived in `prepare` from the raw level
/// against the supplied policy boundary (schema v19). The
/// rest of the core matches on this enum.
pub enum FlareSeverity {
    /// Settled reading: no flare response.
    None,
    /// Mild flare: effort hold only, no erector dose cut.
    Mild,
    /// Full flare: load/RIR response plus the erector dose ceiling.
    Full,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One symptom reading: the recorded level plus the severity
/// `prepare` derived from it.
pub struct FlareReading {
    pub level: u8,
    pub severity: FlareSeverity,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
/// Erector dose load ceiling (schema v10). `bodyweight` is a
/// distinct state, not `added_kg: 0.0`: a zero added load and a
/// bodyweight ceiling prescribe the same load today, but only
/// the typed form says which was meant, and no float equality
/// decides whether the dose changed an item.
pub enum DoseCeiling {
    Bodyweight,
    AddedKg { kg: f64 },
}

impl DoseCeiling {
    /// The load the ceiling prescribes, kg (bodyweight = 0 added).
    #[must_use]
    pub fn load_kg(&self) -> f64 {
        match self {
            Self::Bodyweight => 0.0,
            Self::AddedKg { kg } => *kg,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Trim facts (schema v8; history derivation schema v22): the
/// supplied exposure/MRV/spinal trim policy plus the history
/// facts `prepare` derives into it. The core removes only
/// non-essential sets/exposures from the winner, in this order —
/// exposure, MRV, spinal — per RESOLVER-ALGORITHM.md.
pub struct TrimFacts {
    pub exposure: ExposureTrimFacts,
    pub mrv: MrvTrimFacts,
    pub spinal: SpinalTrimFacts,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One prior spinal exposure count for the week.
pub struct SpinalMixEntry {
    pub exercise_id: String,
    pub exposures: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// How one candidate's working load is derived (schema v15,
/// issue #105). Typed so the core matches the shape instead of
/// decoding scheme/taxonomy booleans into a load rule of its own:
/// the adapter judges which shape the history supports and stamps
/// the evidence; the core validates the fact against the slot and
/// candidate facts, recomputes the base load from the evidence,
/// and applies every modifier itself. No load reaches a
/// prescription without passing through that validation.
pub enum LoadFactKind {
    /// Core-solved from `e1rm_basis` at the final reps/RIR.
    E1rm,
    /// Bodyweight work: added load is zero by definition.
    Bodyweight,
    /// Power/quality-stop work: intent, not a load target. The
    /// base is zero for bodyweight work, unknown for implement
    /// work (never an invented implement load).
    PowerQuality,
    /// Double progression from the latest working load and the
    /// judged hold/add-increment decision.
    DoubleProgression,
    /// Time-based work (reps are seconds): the latest working
    /// load, zero for bodyweight work, unknown without history.
    TimeBased,
    /// Not loadable: no external load is prescribed from a basis;
    /// a previously managed load may be restated, never invented.
    NotLoadable,
    /// e1RM-sourced with no usable basis: reuse the latest
    /// working load, stated as evidence.
    LatestLoad,
    /// No executable load basis exists; `unknown_reason` names why.
    Unknown,
}

impl LoadFactKind {
    /// Wire/output label.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::E1rm => "e1rm",
            Self::Bodyweight => "bodyweight",
            Self::PowerQuality => "power_quality",
            Self::DoubleProgression => "double_progression",
            Self::TimeBased => "time_based",
            Self::NotLoadable => "not_loadable",
            Self::LatestLoad => "latest_load",
            Self::Unknown => "unknown",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Judged double-progression decision (PRG-DP-001), adapter-side
/// over the comparable-set history; the core applies it to the
/// prior load, it does not re-judge the history.
pub enum ProgressionDecision {
    HoldLoad,
    AddIncrement,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Why a load fact carries no base load. Present exactly when
/// `base_load_kg` is `None` on a non-e1RM fact.
pub enum LoadUnknownReason {
    /// Power implement work has no load target.
    PowerQualityStopNoLoadTarget,
    /// No usable e1RM basis and no earlier working load.
    NoE1rmBasis,
    /// No earlier working load to progress or restate.
    NoWorkingHistory,
    /// A bodyweight load source on a non-bodyweight exercise.
    BodyweightSourceMismatch,
}

impl LoadUnknownReason {
    /// Wire/output label.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::PowerQualityStopNoLoadTarget => "power_quality_stop_no_load_target",
            Self::NoE1rmBasis => "no_e1rm_basis",
            Self::NoWorkingHistory => "no_working_history",
            Self::BodyweightSourceMismatch => "bodyweight_source_mismatch",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One candidate's load fact, derived in prepare from the raw
/// history rows (schema v21); never on the wire.
///
/// `base_load_kg` is the pre-modifier load the evidence supports;
/// the core recomputes it from `prior_load_kg`/`decision` and the
/// candidate rounding increment and rejects a fact that disagrees,
/// then scales it by the combined modifier ratio it decides
/// (continuity, injury/per-lift, deload, flare hold, load-stack,
/// technique). `evidence_ref` names the set the prior load came
/// from, for provenance; it is present exactly when a prior load
/// is. An e1RM fact carries none of these: the basis is the
/// evidence and the core solves the load.
pub struct LoadFact {
    pub kind: LoadFactKind,
    pub base_load_kg: Option<f64>,
    pub prior_load_kg: Option<f64>,
    pub decision: Option<ProgressionDecision>,
    pub evidence_ref: Option<String>,
    pub unknown_reason: Option<LoadUnknownReason>,
}

impl Default for LoadFact {
    /// The explicit unknown shape: no basis, no earlier load.
    /// `prepare` always overwrites it from the history rows; the
    /// default exists so the wire can omit the derived fact.
    fn default() -> Self {
        Self {
            kind: LoadFactKind::Unknown,
            base_load_kg: None,
            prior_load_kg: None,
            decision: None,
            evidence_ref: None,
            unknown_reason: Some(LoadUnknownReason::NoE1rmBasis),
        }
    }
}

impl LoadFact {
    /// A known positive base load the modifiers can scale.
    #[must_use]
    pub fn has_positive_base(&self) -> bool {
        self.base_load_kg.is_some_and(|load| load > 0.0)
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// PRG-RIR-001 allowed RIR window for one exercise.
pub struct RirWindow {
    pub min: WorkingRir,
    pub max: WorkingRir,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Session-fit facts (schema v9, issue #96 PR C): technique
/// throttle (MOD-TECH-001), minimum session (MOD-MIN-001) and
/// time fit (MOD-TIME-001). Request state is stamped by the
/// adapter; every constant is YAML-owned and supplied — a
/// missing key fails the export, and no policy number is
/// compiled into the core. Stage order in the core is the
/// documented stage order: technique, minimum, time fit.
pub struct SessionFitFacts {
    pub technique: TechniqueFacts,
    pub minimum: MinimumFacts,
    pub time_fit: TimeFitFacts,
    /// Accessory-only rescue (schema v15, issue #105): when no
    /// eligible main lift exists, essential slots are omitted and
    /// accessory sets fill toward the minimum-session target
    /// (requested minimum, else YAML default, capped by time fit)
    /// within the per-slot/volume/spinal/time caps, instead of the
    /// session failing. False only for a forced
    /// substitution/addition document, whose single chosen slot
    /// must resolve or refuse explicitly, never be rescued away.
    pub accessory_fallback_enabled: bool,
    pub config: SessionFitConfig,
    /// Resolver setting: a structured item cut to one set keeps
    /// its top set alone instead of becoming a straight set
    /// (the finalisation resize rule, applied in-core now that
    /// the core owns the set cuts that can reach one set).
    pub protect_top_set: bool,
    /// e1RM window in days (thresholds YAML), for the minimum
    /// gate's unknown-load wording only.
    pub e1rm_window_days: u32,
    /// The athlete chose a recovery session during an illness episode
    /// (MOD-ILL-001, schema v31); the core shapes it. `None` otherwise.
    pub illness_recovery: Option<IllnessRecovery>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// A chosen recovery session.
pub struct IllnessRecovery {
    /// Length the athlete asked for, if any.
    pub target_minutes: Option<u32>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Facts for shaping an accessory-only session (schema v30).
pub struct AccessoryShapeFacts {
    /// Movement pattern of every slot in the pool.
    pub slot_patterns: Vec<AccessorySlotPattern>,
    /// Raw dated training rows over `pattern_history_days`, one per
    /// logged set, reduced to date and pattern.
    pub history: Vec<PatternTrained>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One pool slot's movement pattern.
pub struct AccessorySlotPattern {
    pub slot_id: String,
    pub pattern: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One logged set's date and movement pattern.
pub struct PatternTrained {
    pub date: String,
    pub pattern: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Technique-throttle request + YAML limits
/// (`technique-throttle.v1.yaml`, always supplied).
pub struct TechniqueFacts {
    /// The athlete declared a technique throttle this session.
    pub requested: bool,
    /// Essential/main work is in scope.
    pub include_main: bool,
    /// Named movement patterns in scope, sorted; `None` is the
    /// default main-work scope. An empty list is malformed:
    /// the adapter normalises empty to the default scope.
    pub patterns: Option<Vec<String>>,
    /// Pattern value in the documented note shape: null (default scope), one pattern string, or
    /// the sorted list with `""` first when main work is also
    /// included.
    pub pattern_note: serde_json::Value,
    pub load_multiplier: f64,
    /// YAML technique RIR floor/cap as working targets: the
    /// type bounds both to the effort scale, so a YAML cap
    /// above 5 is malformed at decode, not a throttle target
    /// on a warm-up (DEC-RIR-01).
    pub rir_floor: WorkingRir,
    pub rir_cap: WorkingRir,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Minimum-session request (schema v24 adds `accessories_only`).
/// The target is resolved adapter-side (explicit request or the
/// YAML default). A normal minimum target must be one of
/// `config.targets_minutes`; an explicit accessory-only session
/// is shaped adapter-side to its requested fill target, which
/// may instead be the profile maximum, so any positive target
/// is accepted exactly when `accessories_only` is set.
pub struct MinimumFacts {
    pub requested: bool,
    pub target_minutes: Option<u32>,
    /// Deeper tier: essential sets may fall to the main floor.
    /// Never set with `accessories_only`: there is no main work.
    pub include_main: bool,
    /// Explicit accessory-only/minimum shape (schema v24): the
    /// adapter supplied only non-essential accessory/power slots
    /// (no main or essential slot, no required patterns), shaped
    /// to `target_minutes`. Typed, so the core never parses the
    /// session-type name to learn the shape. Distinct from the
    /// accessory-only rescue, which reacts to an empty main pool
    /// inside a requested normal session.
    pub accessories_only: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Time-fit facts: the athlete profile's required maximum
/// session minutes. No fallback target exists; `enabled` is
/// false only for a forced substitution/addition document,
/// whose rest-of-session shape is already fixed.
pub struct TimeFitFacts {
    pub enabled: bool,
    pub target_minutes: u32,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Minimum-session YAML constants (`minimum-session.v1.yaml`),
/// supplied in full: targets/default, set floors, the estimate
/// seconds both fit stages judge from, and the accessory
/// per-slot cap. There is no separate accessory-fallback length:
/// the rescue fills toward the minimum target/default.
pub struct SessionFitConfig {
    pub targets_minutes: Vec<u32>,
    pub default_target_minutes: u32,
    pub accessory_floor_sets: u32,
    pub main_lift_floor_sets: u32,
    pub set_seconds: u32,
    pub warmup_set_seconds: u32,
    pub pattern_history_days: u32,
    pub accessory_max_sets: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Exposure (acute:chronic) trim facts. The report facts are
/// derived by `prepare` from continuity sets and the volume
/// policy (schema v22); the core owns the trim arithmetic and
/// the note outcome. Trim guardrails are YAML `exposure.trim`,
/// supplied — a missing key fails the export.
pub struct ExposureTrimFacts {
    /// Athlete opt-in (profile `exposure_trim_enabled`).
    pub enabled: bool,
    /// Derived report signal (typed, schema v10); not on the wire.
    #[serde(skip)]
    pub signal: ExposureSignal,
    /// Acute:chronic ratio, if computable; derived, not on the wire.
    #[serde(skip)]
    pub ratio: Option<f64>,
    /// Abstention reasons when the report cannot judge, in the
    /// stated evaluation order; derived, not on the wire.
    #[serde(skip)]
    pub abstain: Vec<String>,
    /// Per-group report rows in sorted group order; `baseline`/
    /// `ratio` are the note-rounded values the outcome carries
    /// back verbatim. Derived, not on the wire.
    #[serde(skip)]
    pub groups: Vec<ExposureGroupFact>,
    pub max_sets_per_session: u32,
    pub max_sets_per_item: u32,
    pub floor_sets: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One exposure report group row (note shape).
pub struct ExposureGroupFact {
    pub group: String,
    pub acute_hard_sets: u32,
    pub chronic_hard_sets: u32,
    pub baseline: f64,
    pub ratio: Option<f64>,
    pub signal: ExposureSignal,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Acute:chronic exposure signal, derived over the configured
/// windows (schema v10 typed fact; derivation schema v22).
/// Only `high` trims; `unknown` is an abstention, never read
/// as normal, and is the pre-`prepare` default.
pub enum ExposureSignal {
    High,
    Normal,
    Low,
    #[default]
    Unknown,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// MRV volume-cap facts: supplied landmark MRV per group (YAML
/// `volume.landmarks`, profile-resolved) plus the prior-window
/// set count `prepare` derives (prior 7 days, same-date session
/// excluded as the work being revised; schema v22).
pub struct MrvTrimFacts {
    /// `volume.apply_mrv_cap` and landmarks configured.
    pub enabled: bool,
    pub groups: Vec<MrvGroupFact>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One landmark group's supplied MRV and derived prior count.
pub struct MrvGroupFact {
    pub group: String,
    pub mrv: u32,
    /// Working sets in the prior 7 days, derived by `prepare`;
    /// not on the wire.
    #[serde(skip)]
    pub prior_sets: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Spinal trim facts: the weekly cap veto (PRG-SPINE-001) judged
/// on the scaled cost — base cost per exposure times the
/// supplied set-count and intensity band factors (rule-document
/// YAML params, profile-resolved) — the same scaled unit
/// selection charges (issue #105 item 2). `prior_cost` is this
/// week's scaled cost before the proposed session, derived by
/// `prepare` from continuity sets and the volume spinal policy
/// (schema v22); the core adds the proposed session's exposures
/// and removes non-essential spinal work while removal actually
/// reduces the week.
pub struct SpinalTrimFacts {
    /// ISO week label, e.g. `2027-W01` (documented note shape);
    /// derived from the session date, not on the wire.
    #[serde(skip)]
    pub week: String,
    pub cap: f64,
    /// Derived prior scaled cost; not on the wire.
    #[serde(skip)]
    pub prior_cost: f64,
    /// Prior exposures this week per exercise (schema v9), so
    /// the minimum gate's spinal-cap issue can name the week's
    /// composition. Derived, not on the wire.
    #[serde(skip)]
    pub prior_mix: Vec<SpinalMixEntry>,
    pub set_factors: Vec<BandFactor>,
    pub intensity_factors: Vec<BandFactor>,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One band factor: first band whose `max` the value reaches.
pub struct BandFactor {
    pub max: f64,
    pub factor: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Injury-ceiling bands + per-lift policy (YAML
/// `thresholds.load_adjustment`), supplied in full.
pub struct LoadAdjustmentSettings {
    /// Score bands, highest `min_score` first: the first band the
    /// ceiling score reaches gives factor + RIR bump. A triggered
    /// per-lift adjustment steps one band down, never further.
    pub factor_bands: Vec<FactorBand>,
    /// RIR target cap after the adjustment bump.
    pub rir_cap: WorkingRir,
    /// Per-lift component weights, keyed `e1rm`/`rir`/`vbt`.
    pub lift_weights: BTreeMap<String, f64>,
    /// Signed adjustment at or below this triggers one step down.
    pub lift_trigger_threshold: f64,
    /// Components of which at least one must be present to trigger.
    pub lift_corroborating: Vec<String>,
    /// Neutral mean RIR of the last session (thresholds YAML
    /// `load_adjustment.lift.rir_reference`): the RIR component is
    /// 0.5 at this value. Supplied since schema v21, when the
    /// components themselves became core-derived.
    pub lift_rir_reference: f64,
    /// e1RM trend tolerance: a latest/prior ratio this far from 1
    /// maps to the ends of the 0..1 component scale.
    pub lift_e1rm_tolerance: f64,
    /// Velocity tolerance, same mapping for velocity versus the
    /// calibration median.
    pub lift_velocity_tolerance: f64,
    /// Prior-e1RM baseline window before the last session, days.
    pub lift_prior_window_days: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One factor band.
pub struct FactorBand {
    pub min_score: f64,
    pub factor: f64,
    pub rir_bump: u32,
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

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// e1RM estimate quality (schema v10 typed fact; wire strings
/// unchanged). Only `ok` earns full exposure credit; `degraded`
/// is a real reading with weaker evidence, not unknown.
pub enum E1rmQuality {
    Ok,
    Degraded,
}

/// How the e1RM basis was selected (thresholds YAML
/// `load.e1rm_source`, or a measured override in force). Typed so
/// provenance is matched, never string-compared.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum E1rmSelector {
    Override,
    BestUsable,
    Median,
    MostRecent,
}

impl E1rmSelector {
    /// Wire/provenance label.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Override => "override",
            Self::BestUsable => "best_usable",
            Self::Median => "median",
            Self::MostRecent => "most_recent",
        }
    }
}

/// Core-derived load basis (schema v21, issue #98 PR 3). `None`
/// on the candidate means unknown: a load must never be invented
/// from it.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct E1rmBasis {
    /// Estimated 1RM in kg.
    pub kg: f64,
    /// Selector quality from the exporter (typed, schema v10).
    pub quality: E1rmQuality,
    /// Age of basis in days, if known.
    pub age_days: Option<i64>,
    /// How the basis was selected, e.g. `best_usable`, `override`.
    pub selector: E1rmSelector,
    /// The stored record the estimate rests on: `set:<session>/<id>`
    /// (the latest contributor for a median) or `e1rm_override:<id>`.
    pub reference: String,
    /// Sets the selector summarised; `None` for an override.
    pub source_sets: Option<u32>,
    /// Age decay already applied to `kg` (1.0 = none).
    pub decay_factor: f64,
    /// Set when `kg` sits further above this lift's recent typical
    /// estimate than the policy allows (DEC-E1RM-PLAUS-01). Advisory.
    pub above_typical: Option<AboveTypical>,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// The recent typical estimate a basis is compared with.
pub struct AboveTypical {
    pub typical_kg: f64,
    pub sets: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// When to report a load base far above recent work
/// (thresholds YAML `plausibility`, DEC-E1RM-PLAUS-01).
pub struct PlausibilityPolicy {
    pub enabled: bool,
    pub reference_days: u32,
    pub min_sets: u32,
    pub max_above_reference: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
// Matches the JSON schema fact-for-fact; the bools are independent facts,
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
    /// Materialised volume-target key (the pattern registry's configured
    /// `volume_key` for the candidate's pattern):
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
    /// Base spinal cost of one exposure (PRG-SPINE-001 ordinal).
    /// Selection charges it scaled by the supplied set-count and
    /// intensity band factors (issue #105 item 2), aggregated per
    /// distinct exercise. `Some(0.0)` means known not to count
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
    /// Dwell counter supplied by the adapter from the mutable host
    /// state (raw counter, not modulo the target); zero when the
    /// host has no row. See `history.dwell_counts`.
    #[serde(skip)]
    pub dwell_count: u32,
    /// Taxonomy boolean properties that hold for this exercise
    /// (catalogue projection), sorted. Injury link clauses and
    /// the back-flare scope match on these names (schema v19,
    /// issue #98 PR 2).
    pub taxonomy_flags: Vec<String>,
    /// Most recent date this exercise was chosen/performed, if known.
    #[serde(skip)]
    pub last_choice_date: Option<String>,
    /// Core-derived suitability rating, filled by `prepare` from
    /// the raw rating rows (schema v19, issue #98 PR 2); not on
    /// the wire. `None` is unrated, distinct from every rating.
    #[serde(skip)]
    pub suitability: Option<Suitability>,
    /// Core-derived hard constraint veto, filled by `prepare`
    /// from the raw constraint records; not on the wire.
    #[serde(skip)]
    pub vetoed: bool,
    #[serde(skip)]
    pub veto_reason: Option<String>,
    /// Core-derived active-injury exclusion (hard, not a
    /// preference), filled by `prepare`; not on the wire.
    #[serde(skip)]
    pub injury_excluded: bool,
    /// Core-derived pattern-registry disablement, filled by
    /// `prepare` from the supplied pattern policy; not on the wire.
    #[serde(skip)]
    pub pattern_disabled: bool,
    #[serde(skip)]
    pub e1rm_basis: Option<E1rmBasis>,
    /// Equipment load increment in kg, if loadable/known.
    pub load_increment_kg: Option<f64>,
    /// Provisional ordinal stimulus rating, 1 (low) to 3 (high), derived
    /// by the exporter from the `local_muscular` demand profile and the
    /// compound flags. `None` = unrated, neutral in stimulus-to-fatigue.
    pub stimulus_rating: Option<u8>,
    /// Core-derived exposure inputs, filled by `derive::prepare`; not on
    /// the wire (issue #98 PR 1).
    #[serde(skip)]
    pub exposure: Option<ExposureInputs>,
    /// Core-derived top-set eligibility fact, filled by `derive::prepare`;
    /// not on the wire (issue #98 PR 1).
    #[serde(skip)]
    pub top_set_would_apply: Option<bool>,
    /// Core-derived outside-policy fact, filled by `derive::prepare`; not
    /// on the wire (issue #98 PR 1).
    #[serde(skip)]
    pub top_set_lift_ineligible: bool,
    /// Core-derived active injury regions this exercise is
    /// linked to, filled by `prepare` (schema v19, issue #98
    /// PR 2); not on the wire. The soft injury-preference load
    /// only counts linked exercises; an empty list means no
    /// active region loads it. Never a filter: hard injury
    /// exclusion is `injury_excluded` above.
    #[serde(skip)]
    pub injury_regions: Vec<String>,
    /// Core-derived continuity anchor, filled by `derive::prepare`; not on
    /// the wire (issue #98 PR 1).
    #[serde(skip)]
    pub continuity: Option<ContinuityAnchor>,
    /// Per-lift component facts plus the core-derived injury
    /// ceiling (schema v19, issue #98 PR 2). The lift components
    /// are history-derived scores; the ceiling is derived in
    /// `prepare` from the raw symptom rows and link policy. The
    /// core derives the factor/RIR bump from the supplied YAML
    /// bands and weights (`settings.load_adjustment`) — no policy
    /// number is compiled in, and neither fact steers selection:
    /// both are load reducers applied to the winner.
    #[serde(skip)]
    pub load_adjustment: CandidateLoadAdjustment,
    /// Core-derived back-flare treatment for this candidate in
    /// this slot, filled by `prepare` from the slot override,
    /// taxonomy flags, essentiality, power classification and
    /// the dated symptom state (schema v19, issue #98 PR 2);
    /// not on the wire. Neither the hold nor the dose steers
    /// selection; both reduce the winner.
    #[serde(skip)]
    pub back_flare_policy: BackFlarePolicy,
    /// Whether the taxonomy marks this exercise bodyweight work
    /// (schema v8): the erector-dose ceiling reads it to tell an
    /// already-bodyweight dose from a load that must come down.
    pub bodyweight: bool,
    /// e1RM decay factor already applied to `e1rm_basis.kg`
    /// (schema v8; 1.0 = no decay or no basis). The load-stack cap
    /// needs it for supplied-base load facts, whose cumulative factor
    /// includes decay exactly as recorded on the item;
    /// core-solved loads exclude it, as they always have (the basis
    /// itself is post-decay).
    #[serde(skip, default = "default_decay_factor")]
    pub decay_factor: f64,
    /// Adapter-supplied load fact (schema v15, issue #105): the
    /// typed shape + evidence the core validates and applies
    /// modifiers to, for every load shape — e1RM, bodyweight,
    /// power/quality-stop, double progression, time-based,
    /// not-loadable, latest-load reuse and explicit unknown.
    #[serde(skip)]
    pub load_fact: LoadFact,
    /// Taxonomy direct-erector flag (schema v9): the minimum
    /// stage's executability gate refuses direct-erector work on
    /// a hinge day (PRG-SCHED-001), so the fact travels.
    pub direct_erector: bool,
    /// PRG-RIR-001 effort window for this exercise, resolved
    /// adapter-side from the rule document (per-exercise override
    /// or default), or `None` when the rule names no window. The
    /// minimum gate judges primary compounds against it.
    pub rir_window: Option<RirWindow>,
    /// Rounding increment the builder stamps on the item
    /// (schema v9), supplied for every candidate — loadable or
    /// not — because technique group scaling and the minimum
    /// gate's executable-load check judge against it, not
    /// against the equipment increment above.
    pub rounding_increment_kg: f64,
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

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Weekly spinal cap and cost already spent (hard veto), in the
/// scaled units of PRG-SPINE-001 (issue #105 item 2): an exposure
/// contributes base cost x set-count band factor x intensity band
/// factor, so five heavy sets cost more than one light set.
pub struct SpinalConstraint {
    /// Weekly spinal cap, scaled units.
    pub cap: f64,
    /// Scaled cost already spent this week before this session,
    /// derived by `prepare` from continuity sets and the volume
    /// spinal policy (schema v22; same unit the proposed session
    /// is charged in, and the same derivation as the spinal
    /// trim's `prior_cost`). Not on the wire.
    #[serde(skip)]
    pub spent: f64,
    /// Set-count band factors (rule-document YAML
    /// `PRG-SPINE-001.params.set_factors`, web-UI overridable via
    /// `spinal.override`); required, never defaulted in core.
    pub set_factors: Vec<BandFactor>,
    /// Intensity (%e1RM) band factors, same provenance.
    pub intensity_factors: Vec<BandFactor>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Weekly volume target/done for one managed ledger group. The
/// group order is supplied (the managed-key order); target/done
/// are derived by `prepare` (schema v22).
pub struct VolumeGroupConstraint {
    /// Ledger group id.
    pub group: String,
    /// Weekly target sets after exemptions, note-rounded;
    /// derived, not on the wire.
    #[serde(skip)]
    pub target_sets: f64,
    /// Sets already done this week, truncated to whole sets;
    /// derived, not on the wire.
    #[serde(skip)]
    pub done_sets: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Volume band the session should land inside.
pub struct VolumeConstraint {
    /// Managed groups in supplied order.
    pub groups: Vec<VolumeGroupConstraint>,
    /// Total weekly band low over every ledger key; derived by
    /// `prepare`, not on the wire.
    #[serde(skip)]
    pub band_low_total_sets: f64,
    /// Total band high; derived, not on the wire.
    #[serde(skip)]
    pub band_high_total_sets: f64,
    /// Band tolerance fraction, e.g. 0.10.
    pub tolerance: f64,
    /// Minimum per-group band half-width, in sets.
    pub band_min_sets: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Top-set intent and back-off parameters.
pub struct TopSetConstraint {
    /// Top-set intent.
    pub intent: TopSetIntent,
    /// Back-off load as a fraction of the top-set load, e.g. 0.85.
    pub backoff_percent: f64,
    /// Ceiling for the top-set RIR.
    pub fallback_above_rir: WorkingRir,
    /// Largest injury/per-lift RIR bump a top set absorbs (the
    /// back-offs take the raised RIR); a larger bump withholds
    /// structure. DEC-RESOLVER-14 *policy*, supplied from YAML
    /// (`resolver.top_set.max_absorbed_rir_bump`) through the
    /// exporter, required on the wire with no code default: how
    /// much caution a top set absorbs is a prescription choice,
    /// not mechanism, so the core must not compile it in. A delta,
    /// not an effort target, so plain `u32` like the other bumps.
    pub max_absorbed_rir_bump: u32,
    /// Top-set RIR configured per named scheme, e.g. maximal/strength.
    /// Unknown scheme names use `default_rir`.
    pub rir_by_scheme: BTreeMap<String, WorkingRir>,
    /// Top-set RIR when no named scheme applies.
    pub default_rir: WorkingRir,
    /// Resolved top-set RIR when no DUP scheme applies (off scheme /
    /// competition peak), before the fallback cap in core. Filled by
    /// `derive::prepare`; not on the wire. `None` = configured RIR above
    /// the ceiling: structure withholds as outside policy. With DUP, the
    /// slot's final-scheme RIR (`DupSlot::top_rir`) wins.
    #[serde(skip)]
    pub top_rir: Option<WorkingRir>,
    /// Session blockers that prevent top-set structure. Filled by
    /// `derive::prepare` (competition taper); not on the wire. An applied
    /// deload and a full flare also block structure and are derived from
    /// their own facts.
    #[serde(skip)]
    pub blockers: TopSetBlockers,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Default, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Session facts that block top-set structure. Deload/flare
/// blockers are derived in-core from their own facts (see
/// `TopSetConstraint::blockers`), never restamped here.
pub struct TopSetBlockers {
    pub taper: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Session-level modifier inputs the core owns. Unknown (`None`) is
/// neutral. Deload and per-lift adjustment have their own fact blocks
/// (`deload`, candidate `load_adjustment`, schema v7); taper only
/// blocks top-set structure and has no load multiplier anywhere.
pub struct ModifierInputs {
    /// Core-derived latest symptom reading known as of the
    /// session date, filled by `prepare` from the raw symptom
    /// rows (schema v19, issue #98 PR 2); not on the wire.
    /// `None` is unknown, never assumed settled.
    #[serde(skip)]
    pub flare: Option<FlareReading>,
    /// Return-to-training calibration fitted in prepare from the raw
    /// history rows (schema v21).
    /// completed return sessions (schema v14, issues #104/#105):
    /// per gap band, the calibrated load factor when the band is
    /// sufficiently observed, else the typed reason the fixed
    /// multiplier stands. Always present, applied or not, so a
    /// missing calibration YAML key fails the export instead of
    /// hiding behind an unrequested stage. The core owns applying
    /// the factor (calibrated else fixed); it never re-fits the
    /// bootstrap, which needs history the document does not carry.
    #[serde(skip)]
    pub continuity_calibration: ContinuityCalibration,
}

/// Continuity gap band. Typed so the band is matched, never
/// string-compared; the label exists only for reason/note strings.
/// The cut-points are supplied policy (`settings.modifiers`
/// `continuity_*_gap_days`, thresholds YAML); which band a gap falls
/// in is core arithmetic over those supplied numbers.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ContinuityBand {
    Short,
    Medium,
    Long,
}

impl ContinuityBand {
    /// Wire/note label for this band.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Short => "short",
            Self::Medium => "medium",
            Self::Long => "long",
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Why a band's calibrated factor does or does not replace the
/// fixed multiplier, judged adapter-side (schema v14). `Applied`
/// is the only status carrying a factor; every other status keeps
/// the fixed rule and names why, so an under-powered band is a
/// stated limitation, never a silent fixed fallback.
pub enum ContinuityBandStatus {
    /// Enough returns and a tight interval: `factor` replaces fixed.
    Applied,
    /// Too few returns in the band or overall; fixed kept.
    Insufficient,
    /// Bootstrap interval wider than the supplied maximum; fixed kept.
    Uncertain,
    /// Calibration disabled in YAML; fixed kept.
    Disabled,
    /// Calibration report-only (`apply: false`); fixed kept.
    ReportOnly,
    /// Calibrated factor equals the fixed rule; nothing to replace.
    EqualsFixed,
    /// The model suggests less reduction than fixed and
    /// `allow_relax_fixed` is off; fixed kept.
    RelaxBlocked,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One band's calibration estimate and its uncertainty. `factor`
/// is `Some` exactly when `status` is `Applied` (validated);
/// `median`/CI are the retention estimate the factor was derived
/// from, carried so the checker can re-derive the factor from the
/// supplied gates instead of trusting it.
pub struct ContinuityBandEstimate {
    pub status: ContinuityBandStatus,
    /// Calibrated load factor replacing the fixed multiplier.
    pub factor: Option<f64>,
    /// Completed returns observed in this band.
    pub n: u32,
    /// Median first-return/pre-gap e1RM ratio, when observed.
    pub median: Option<f64>,
    /// Bootstrap interval low end at the supplied confidence.
    pub ci_low: Option<f64>,
    /// Bootstrap interval high end at the supplied confidence.
    pub ci_high: Option<f64>,
    /// Adapter-judged reason, for the note; never parsed by the core.
    pub reason: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// The three band estimates, named fields rather than a map so a
/// missing band is malformed, never a default.
pub struct ContinuityBands {
    pub short: ContinuityBandEstimate,
    pub medium: ContinuityBandEstimate,
    pub long: ContinuityBandEstimate,
}

impl ContinuityBands {
    /// The estimate for one band.
    #[must_use]
    pub fn get(&self, band: ContinuityBand) -> &ContinuityBandEstimate {
        match band {
            ContinuityBand::Short => &self.short,
            ContinuityBand::Medium => &self.medium,
            ContinuityBand::Long => &self.long,
        }
    }

    /// All three estimates in band order.
    #[must_use]
    pub fn bands(&self) -> [(ContinuityBand, &ContinuityBandEstimate); 3] {
        [
            (ContinuityBand::Short, &self.short),
            (ContinuityBand::Medium, &self.medium),
            (ContinuityBand::Long, &self.long),
        ]
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Calibration fact block (schema v14): band estimates plus the
/// YAML gates they were judged against, supplied so the core and
/// the checker can validate status/factor consistency from the
/// document alone. Fit inputs that cannot move the outcome once
/// the estimates exist (ratio plausibility bounds, bootstrap
/// draws, seed) stay adapter-side with the history.
pub struct ContinuityCalibration {
    pub bands: ContinuityBands,
    /// Returns across all bands (the sum of the band counts).
    pub n_total: u32,
    /// Bootstrap confidence level the intervals state (YAML).
    pub confidence: f64,
    /// YAML master switch, as resolved for this build.
    pub enabled: bool,
    /// YAML apply switch: false is report-only.
    pub apply: bool,
    /// YAML minimum returns per band for a calibrated factor.
    pub min_returns_per_band: u32,
    /// YAML minimum returns overall for a calibrated factor.
    pub min_total_returns: u32,
    /// YAML widest usable bootstrap interval.
    pub max_ci_width: f64,
    /// YAML floor under a calibrated factor.
    pub factor_floor: f64,
    /// YAML: may calibration relax the fixed reduction?
    pub allow_relax_fixed: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Last-performance anchor for the continuity modifier.
pub struct ContinuityAnchor {
    pub gap_days: Option<u32>,
    pub anchor_load_kg: Option<f64>,
    pub anchor_e1rm_kg: Option<f64>,
}

impl Default for ContinuityCalibration {
    /// No observed returns: every band insufficient, fixed
    /// multipliers stand. `prepare` always overwrites it from
    /// the history rows/policy; the default exists so the wire
    /// can omit the derived fact.
    fn default() -> Self {
        fn band() -> ContinuityBandEstimate {
            ContinuityBandEstimate {
                status: ContinuityBandStatus::Insufficient,
                factor: None,
                n: 0,
                median: None,
                ci_low: None,
                ci_high: None,
                reason: String::new(),
            }
        }
        Self {
            bands: ContinuityBands {
                short: band(),
                medium: band(),
                long: band(),
            },
            n_total: 0,
            confidence: 0.95,
            enabled: false,
            apply: false,
            min_returns_per_band: 0,
            min_total_returns: 0,
            max_ci_width: 0.0,
            factor_floor: 0.0,
            allow_relax_fixed: false,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Algorithm settings. Hierarchy shape is code; thresholds, class
/// values and constants are supplied (since schema v5: role-quality settings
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
    /// Competition-window policy (none/peak/taper), supplied (schema v18,
    /// issue #98 PR 1).
    pub competition: CompetitionSettings,
    /// Injury-ceiling bands + per-lift weights/threshold (schema v7),
    /// exported from `thresholds.v1.yaml` `load_adjustment`; a missing
    /// YAML key fails the export, never a code default.
    pub load_adjustment: LoadAdjustmentSettings,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Competition-window policy: days before competition that shape top-set
/// structure, from the resolver settings profile (schema v18, issue #98 PR 1).
pub struct CompetitionSettings {
    pub override_enabled: bool,
    pub peak_weeks: u32,
    pub taper_days: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Clean modifier policy constants (P2). Every number that can move a
/// load is here, supplied in the document, never buried in core code.
pub struct ModifierSettings {
    /// Full-flare multiplier for main/spinal-loading lifts.
    pub flare_load_multiplier: f64,
    /// Full-flare RIR floor (YAML threshold, working target).
    pub flare_rir_floor: WorkingRir,
    /// Mild-flare main-lift RIR floor (YAML threshold).
    pub mild_flare_rir_floor: WorkingRir,
    /// Short-gap cut-point (schema v14): at/above it the RIR bump
    /// applies with no fixed load reduction (the fixed short
    /// factor is the identity, by definition of the band); a
    /// calibrated short factor may still reduce.
    pub continuity_short_gap_days: u32,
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
    /// Automatic load-stack floor (schema v8, issue #96 PR B): the
    /// cumulative automatic reduction (flare/continuity, injury
    /// ceiling/per-lift, deload) may not pass this factor; the core
    /// raises the load back to the floor instead of letting
    /// independent safety cuts compound past it. YAML
    /// `thresholds.modifiers.automatic_load_stack_floor`, supplied.
    pub automatic_load_stack_floor: f64,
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
    /// Deficit-fill tolerance fraction for the volume scales;
    /// `None` on scales tolerance does not apply to (schema v10:
    /// no serde default and no `0.0` filler the core must decode
    /// as "not applicable").
    pub tolerance: Option<f64>,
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
/// (since schema v5, issue #88): before this, thresholds/classes were
/// compiled constants and a config edit silently did not move Rust.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RoleQualitySettings {
    /// Role comparison order, e.g. `["main", "secondary", "accessory"]`.
    pub role_priority: Vec<String>,
    /// Criterion order per role.
    pub criteria: RoleQualityCriteria,
    /// Specificity scale (`same_lift`/`same_pattern`/
    /// `other_permitted_pattern` + missing).
    pub specificity: ClassScale,
    /// Exposure band settings.
    pub exposure: ExposureSettings,
    /// Suitability classes.
    pub suitability: SuitabilityClasses,
    /// Complementarity scale (`same_pattern`/`complementary`).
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
    /// Core-derived regions with an active reading for this
    /// date, filled by `prepare` (schema v19, issue #98 PR 2);
    /// not on the wire.
    #[serde(skip)]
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

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Template flare override carried by a slot (schema v19).
/// `None` on the slot is the derived treatment; there is no
/// exemption value.
pub enum FlareOverride {
    HoldEffort,
    ErectorDose,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Raw safety rows and resolved safety policy (schema v19,
/// issue #98 PR 2).
///
/// The adapter extracts bounded raw records — symptom rows in
/// the entry-age window plus the latest carry-in row per
/// region, the latest suitability rating per pool candidate,
/// and constraint records that can match the pool plus their
/// supersession chains — and supplies the resolved YAML
/// policy (injury regions and link clauses, load-ceiling
/// values, flare severity/dose policy, suitability defaults,
/// pattern enablement/power classification). The core derives
/// the injury/flare state, eligibility facts, per-lift injury
/// ceiling and back-flare treatment in `prepare`; no derived
/// safety fact is on the wire. The document stays in memory:
/// snapshots store its hash and diagnostics, not these rows.
pub struct SafetyInput {
    pub symptom_rows: Vec<SymptomRow>,
    pub suitability_rows: Vec<SuitabilityRow>,
    pub constraint_rows: Vec<ConstraintRow>,
    /// Injury-region policy in configured order; active-region
    /// order follows it.
    pub injury_regions: Vec<InjuryRegionPolicy>,
    /// Exposure-model set weights (injuries YAML
    /// `load_weights`, schema v23): a directly linked working
    /// set counts `direct`, an indirectly linked set
    /// `indirect`, toward a region's `min_session_load`.
    /// Supplied policy, validated fail-fast; the same weights
    /// judge the local-deload exposure model in `prepare`.
    pub load_weights: LoadWeights,
    pub load_ceiling: LoadCeilingPolicy,
    pub flare_policy: FlarePolicy,
    /// Flags an absent field on an existing rating means
    /// (athlete-state vocabulary, supplied so the core compiles
    /// in no default).
    pub suitability_defaults: Suitability,
    /// Pattern registry projection: enablement and power
    /// classification per pattern. A candidate pattern absent
    /// here is disabled (fail closed, never silently permitted).
    pub patterns: BTreeMap<String, PatternPolicy>,
    /// Any constraint or suitability rating is recorded at all, not only
    /// for the pool (schema v33).
    pub athlete_state_recorded: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One raw symptom-log row. `logged_on` is the event date the
/// athlete declared; `recorded_on` is when the row was
/// entered. Known-as-of derivations (injury state, modifier
/// flare) require both on or before the session date; the
/// dated back-flare state reads the declared date alone, as
/// the dated-state contract states.
pub struct SymptomRow {
    pub log_id: u64,
    pub region: String,
    pub logged_on: String,
    pub recorded_on: String,
    pub timing: String,
    /// Level on the agreed symptom scale; validated against
    /// [`MAX_FLARE_LEVEL`] in `prepare`.
    pub level: u8,
    /// Athlete attribution (schema v23): the completed session
    /// the reading is attributed to, if any. Attribution is
    /// suspicion, not cause; only the local-deload scope
    /// derivation reads it, under supplied policy.
    pub attributed_session_id: Option<String>,
    /// Lift named on the attributed reading, if any.
    pub attributed_exercise_id: Option<String>,
    /// Attribution confidence label, if any; validated against
    /// the stored vocabulary in `prepare`.
    pub attribution_confidence: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One raw suitability rating row. Absent flags are explicit
/// `None` and take `suitability_defaults`; no row at all is
/// unrated, which is a different state.
pub struct SuitabilityRow {
    pub exercise_id: String,
    pub rated_on: String,
    pub can_do: Option<bool>,
    pub will_do: Option<bool>,
    pub feels_bad: Option<bool>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Stored constraint severity. Only `hard_exclude` vetoes;
/// caution/monitor records travel so the core, not the
/// adapter, makes that judgement.
pub enum ConstraintSeverity {
    HardExclude,
    Caution,
    Monitor,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One raw athlete-constraint record, including supersession
/// and retirement tombstones. Declared dates govern: `since`
/// is the onset (absent = always in force), `settled_on` the
/// first day the rule no longer applies, a successor ends its
/// predecessor from the successor's own onset, and a
/// tombstone ends its chain from the day it was recorded.
pub struct ConstraintRow {
    pub constraint_id: u64,
    pub supersedes_constraint_id: Option<u64>,
    pub retired: bool,
    pub kind: String,
    pub region: String,
    pub severity: ConstraintSeverity,
    pub forbidden_exercises: Vec<String>,
    pub forbidden_patterns: Vec<String>,
    pub since: Option<String>,
    pub settled_on: Option<String>,
    pub recorded_on: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One injury region's resolved policy: whether it joins the
/// injury signal, how old its latest reading may be while
/// still supporting an active state, and the link clauses
/// naming which exercises load it directly/indirectly or
/// provoke it without loading it.
pub struct InjuryRegionPolicy {
    pub region: String,
    /// Display label, for structured local-deload evidence.
    pub label: String,
    pub signal_enabled: bool,
    /// Whether this region joins the local-deload trigger
    /// (injuries YAML `policy.deload`, schema v23).
    pub deload_enabled: bool,
    /// Whether athlete attribution may narrow this region's
    /// local-deload scope (`policy.attribution_scope`,
    /// profile-resolved). The per-region flag is the authority;
    /// changing it affects only attribution narrowing.
    pub attribution_scope_enabled: bool,
    /// Weighted working sets for a session to count as an
    /// exposure of this region (`min_session_load`).
    pub min_session_load: u32,
    pub max_entry_age_days: u32,
    pub direct: ExerciseLink,
    pub indirect: ExerciseLink,
    pub irritants: ExerciseLink,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Exposure-model set weights (injuries YAML `load_weights`).
pub struct LoadWeights {
    pub direct: u32,
    pub indirect: u32,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One link clause: clauses are OR-ed. A candidate matches by
/// exercise id, taxonomy pattern, primary muscle, or a
/// taxonomy boolean flag that holds for it.
pub struct ExerciseLink {
    pub patterns: Vec<String>,
    pub muscles: Vec<String>,
    pub flags: Vec<String>,
    pub exercises: Vec<String>,
}

impl ExerciseLink {
    /// Whether this clause links `candidate`.
    #[must_use]
    pub fn matches(&self, candidate: &Candidate) -> bool {
        if self.exercises.iter().any(|id| id == &candidate.exercise_id) {
            return true;
        }
        if let Some(pattern) = &candidate.pattern {
            if self.patterns.iter().any(|item| item == pattern) {
                return true;
            }
        }
        if self
            .muscles
            .iter()
            .any(|muscle| candidate.primary_muscles.iter().any(|item| item == muscle))
        {
            return true;
        }
        self.flags
            .iter()
            .any(|flag| candidate.taxonomy_flags.iter().any(|item| item == flag))
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Active-flare load-ceiling policy (injuries YAML
/// `load_ceiling`, profile-resolved): a directly linked lift
/// is capped at `direct` and an indirectly linked lift at
/// `indirect`. The region carrying `flare_policy.back_region`
/// never caps here because MOD-BACK-001 owns its response.
pub struct LoadCeilingPolicy {
    pub direct: f64,
    pub indirect: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Flare policy (injuries/thresholds YAML, resolved): which
/// region the back-flare stage reads, the mild/full severity
/// boundary on the symptom scale, and the erector dose
/// ceiling a full flare applies. The core derives severity
/// from the raw level against this boundary; no level
/// literal is compiled in.
pub struct FlarePolicy {
    pub back_region: String,
    pub mild_max_level: u8,
    pub full_min_level: u8,
    pub erector_sets: u32,
    pub erector_dose: DoseCeiling,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One pattern's registry classification.
pub struct PatternPolicy {
    pub enabled: bool,
    pub power: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Raw training-history rows and resolved history policy (schema
/// v21, issue #98 PR 3; the adapter-supplied dwell counter is schema
/// v22).
///
/// Each derivation reads its own bounded row list, complete for
/// that derivation, so no derivation silently judges a subset
/// another derivation happened to ship:
///
/// * `candidate_days`: distinct working days strictly before the
///   session, per pool candidate (last-used date);
/// * `dwell_counts`: the host's current mutable dwell counter per
///   candidate, raw and not reduced modulo the target; absent = 0;
/// * `e1rm_sets`: working sets of pool candidates and their
///   history equivalents inside the e1RM window (basis/decay);
/// * `load_sets`: every set of the last `window_sessions`
///   sessions containing a candidate/equivalent, plus that
///   lift's latest working-load set as a carry-in (load fact and
///   the PRG-DP-001 progression decision);
/// * `lift_sets`: working sets on each candidate's last working
///   date and in the prior-baseline window before it, canonical
///   lift including history equivalents (per-lift components);
/// * `vbt_sets`: velocity-bearing working sets of candidates
///   with a VBT family and of their family members, full history
///   (the recent window is primary; older sets are the stated
///   fallback, so the bound is velocity-bearing, not a date);
/// * `continuity_sets`: working sets of every exercise on or
///   before the session date (return calibration needs returns
///   older than any prescription window).
///
/// Rows are clean records only: voided sets/sessions and
/// superseded rows are resolved by extraction, as are effective
/// velocities (override, stored mean, per-rep mean). Everything
/// that selects, fits or judges from the rows is derived in
/// `prepare`. The document stays in memory: snapshots store its
/// hash and diagnostics, not these rows.
pub struct HistoryInput {
    pub candidate_days: BTreeMap<String, Vec<String>>,
    /// Adapter-supplied current dwell counter per candidate, from
    /// the mutable host state. Raw value (no modulo); absent = 0.
    pub dwell_counts: BTreeMap<String, u32>,
    /// History equivalents per pool candidate, taxonomy order:
    /// exercises whose history counts as the candidate's.
    pub equivalents: BTreeMap<String, Vec<String>>,
    /// Whether an e1RM is meaningful per exercise appearing in
    /// the row lists (taxonomy projection; absent = not
    /// applicable, fail closed).
    pub e1rm_applicable: BTreeMap<String, bool>,
    pub e1rm_sets: Vec<HistorySet>,
    pub load_sets: Vec<HistorySet>,
    pub lift_sets: Vec<HistorySet>,
    pub vbt_sets: Vec<HistorySet>,
    pub continuity_sets: Vec<HistorySet>,
    /// Measured e1RM override rows for pool candidates effective
    /// on or before the session date.
    pub overrides: Vec<E1rmOverrideRow>,
    /// Override withdrawal rows, same bound.
    pub withdrawals: Vec<E1rmWithdrawalRow>,
    pub e1rm_policy: E1rmPolicy,
    pub progression_policy: ProgressionPolicy,
    pub lift_policy: LiftPolicy,
    pub vbt_policy: VbtPolicy,
    pub continuity_policy: ContinuityPolicy,
}

/// One recorded data-quality flag on a history set.
///
/// The wire form is the stored flag name. The known names are
/// variants, so a derivation matches on the type, never on a
/// string literal a rename could silently break: renaming a
/// stored flag means renaming it here and at its single
/// definition in the host's ingestion layer together. An
/// unrecognised name is preserved as [`SetFlag::Other`] rather
/// than rejected: a flag this core does not judge must not make
/// the whole document malformed, and it round-trips unchanged.
#[derive(Debug, Clone, PartialEq, Eq, Hash)]
pub enum SetFlag {
    Warmup,
    RepsTypo,
    SecondsNotReps,
    LoadBasisUnknown,
    NoRir,
    SuspectRir,
    Other(String),
}

impl SetFlag {
    /// The stored/wire name of this flag.
    #[must_use]
    pub fn as_str(&self) -> &str {
        match self {
            Self::Warmup => "WARMUP",
            Self::RepsTypo => "REPS_TYPO",
            Self::SecondsNotReps => "SECONDS_NOT_REPS",
            Self::LoadBasisUnknown => "LOAD_BASIS_UNKNOWN",
            Self::NoRir => "NO_RIR",
            Self::SuspectRir => "SUSPECT_RIR",
            Self::Other(name) => name,
        }
    }
}

impl From<&str> for SetFlag {
    fn from(name: &str) -> Self {
        match name {
            "WARMUP" => Self::Warmup,
            "REPS_TYPO" => Self::RepsTypo,
            "SECONDS_NOT_REPS" => Self::SecondsNotReps,
            "LOAD_BASIS_UNKNOWN" => Self::LoadBasisUnknown,
            "NO_RIR" => Self::NoRir,
            "SUSPECT_RIR" => Self::SuspectRir,
            other => Self::Other(other.to_string()),
        }
    }
}

impl Serialize for SetFlag {
    fn serialize<S: serde::Serializer>(&self, serializer: S) -> Result<S::Ok, S::Error> {
        serializer.serialize_str(self.as_str())
    }
}

impl<'de> Deserialize<'de> for SetFlag {
    fn deserialize<D: serde::Deserializer<'de>>(deserializer: D) -> Result<Self, D::Error> {
        let name = String::deserialize(deserializer)?;
        Ok(Self::from(name.as_str()))
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One raw clean set record. Absent measurements are explicit
/// `None`, never zero: a missing load/RIR/velocity is unknown,
/// and each derivation states what unknown means for it.
pub struct HistorySet {
    pub set_id: u64,
    pub session_id: String,
    pub exercise_id: String,
    /// ISO date the set was performed.
    pub date: String,
    pub load_kg: Option<f64>,
    /// How `load_kg` is based (`external`, `bodyweight_total`,
    /// `added`, `unknown`, ...), as recorded.
    pub load_basis: Option<String>,
    pub reps: Option<f64>,
    /// Recorded RIR cell, unclassified: the effort/warm-up/
    /// missing classification is derived, never pre-judged.
    pub rir: Option<f64>,
    pub is_working_set: bool,
    /// Recorded data-quality flags, typed at extraction from the
    /// stored flag list (see [`SetFlag`]).
    pub flags: Vec<SetFlag>,
    /// Effective mean velocity, when measured.
    pub velocity_mps: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One measured e1RM override record. The override in force is
/// derived: latest effective row wins, expiry and withdrawals
/// judged in `prepare`.
pub struct E1rmOverrideRow {
    pub override_id: u64,
    pub exercise_id: String,
    pub e1rm_kg: f64,
    pub effective_from: String,
    pub expires_on: Option<String>,
    pub created_at: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One override withdrawal record: an explicit "no override"
/// from its effective date.
pub struct E1rmWithdrawalRow {
    pub withdrawal_id: u64,
    pub exercise_id: String,
    pub effective_from: String,
    pub created_at: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// e1RM basis policy (thresholds YAML `load` plus the decay
/// document, profile-resolved; required, never defaulted).
pub struct E1rmPolicy {
    pub window_days: u32,
    pub robust_window_days: u32,
    /// Highest reps whose estimate is full quality; beyond it the
    /// estimate is `degraded` (thresholds YAML
    /// `load.e1rm_max_reliable_reps`, profile-resolved).
    pub max_reliable_reps: u32,
    /// Highest reps an estimate accepts at all (thresholds YAML
    /// `load.e1rm_max_usable_reps`, profile-resolved).
    pub max_usable_reps: u32,
    /// Selector for set-derived bases; `override` is not a
    /// selector and is rejected in `prepare`.
    pub source: E1rmSelector,
    pub decay: DecayPolicy,
    pub plausibility: PlausibilityPolicy,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Age decay for an e1RM estimate or measured override
/// (`e1rm-decay.v1.yaml`, profile-resolved). A gap reaching the
/// continuity medium band suspends decay: the continuity
/// modifier owns that absence, and decaying as well would
/// double-count it.
pub struct DecayPolicy {
    pub apply: bool,
    pub grace_days: f64,
    pub weekly_decay: f64,
    pub max_decay: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Double-progression policy (rule document PRG-DP-001 params
/// plus template rep ranges; required, never defaulted).
pub struct ProgressionPolicy {
    /// Comparable sets must reach the rep-range top at or above
    /// this RIR for the load to add an increment.
    pub min_rir_at_top: i64,
    /// Sessions containing the lift that the decision judges.
    pub window_sessions: u32,
    /// Candidates the rule scopes in; others always hold.
    pub scoped_exercise_ids: Vec<String>,
    /// Rep-range top per candidate, `None` when no template
    /// range names the lift (the decision then always holds).
    pub rep_range_top_by_exercise: BTreeMap<String, Option<u32>>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Per-lift component switch. The component policy numbers
/// travel in `settings.load_adjustment`; this flag exists so a
/// forced amendment document can state that load reduction does
/// not apply to the chosen pick, exactly as it neutralises the
/// other session stages.
pub struct LiftPolicy {
    pub enabled: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// VBT calibration policy (profile/YAML `vbt.*`, resolved;
/// required, never defaulted). The core derives only the
/// per-lift component's calibration median from it; target
/// issuance stays a host concern.
pub struct VbtPolicy {
    /// Recent-window days; older sets are the fallback frame.
    pub window_days: u32,
    pub min_sets_lift: u32,
    pub min_sessions_lift: u32,
    pub min_sets_family: u32,
    pub min_distinct_loads: u32,
    pub min_load_span: f64,
    pub min_load_fraction: f64,
    pub reps_min: u32,
    pub reps_max: u32,
    pub fit_rir_low: WorkingRir,
    pub fit_rir_high: WorkingRir,
    pub outlier_k: f64,
    pub outlier_min_group: u32,
    pub outlier_passes: u32,
    pub pooled_min_sets_per_rep: u32,
    pub min_distinct_reps: u32,
    /// VBT family per exercise appearing in `vbt_sets`
    /// (taxonomy projection; absent/`None` = not a VBT lift).
    pub family_by_exercise: BTreeMap<String, Option<String>>,
    /// Target RIR band per pool candidate (PRG-RIR-001): the
    /// flat calibration median describes this effort.
    pub target_rir_by_exercise: BTreeMap<String, RirWindow>,
    /// Lifts that get no target, whatever the calibration says
    /// (`vbt.unreliable_exercises`, schema v32).
    pub unreliable_exercises: Vec<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Continuity calibration policy (`continuity-calibration.v1.yaml`,
/// profile-resolved; required, never defaulted). Band cut-points
/// and fixed multipliers travel in `settings.modifiers`.
pub struct ContinuityPolicy {
    pub enabled: bool,
    pub apply: bool,
    pub min_returns_per_band: u32,
    pub min_total_returns: u32,
    pub max_gap_days: u32,
    pub min_ratio: f64,
    pub max_ratio: f64,
    pub bootstrap_samples: u32,
    pub confidence: f64,
    pub max_ci_width: f64,
    pub factor_floor: f64,
    pub allow_relax_fixed: bool,
    /// Bootstrap seed: the fit is reproducible from the supplied
    /// policy alone (`SplitMix64` draws, stated in `prepare`).
    pub seed: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Raw volume-history rows and resolved volume policy (schema
/// v22, issue #98 PR 4).
///
/// Working sets are not repeated here: `history.continuity_sets`
/// already carries every clean working set at or before the
/// session, and every derivation below filters those rows by its
/// own window. This block adds only what continuity sets cannot
/// state:
///
/// * `breaks`: declared-break rows intersecting the union of the
///   under-MEV reset window and the exposure window, with the
///   cancellation closure in both directions (a cancellation
///   outside the window still cancels a break inside it);
/// * `deload_applied_dates`: applied-deload record dates inside
///   the exposure window;
/// * `exemptions`: volume-exemption rows effective in the
///   session's ISO week;
/// * `exercise_projection`: every taxonomy exercise's pattern,
///   volume-target key, primary muscles, taxonomy flags and
///   spinal classification;
/// * `policy`: the resolved volume/budget/exposure/spinal YAML
///   policy each derivation judges from. Ledger keys are the
///   ordered `budget.weekly_target` groups and managed keys are
///   the ledger groups with landmarks; no key list is compiled
///   into the core or duplicated in the document.
///
/// Extraction bounds rows and resolves record identity only;
/// every judgement over them is derived in `prepare`. The
/// document stays in memory: snapshots store its hash and
/// diagnostics, not these rows.
pub struct VolumeInput {
    pub breaks: Vec<BreakRow>,
    pub deload_applied_dates: Vec<String>,
    pub exemptions: Vec<ExemptionRow>,
    pub exercise_projection: BTreeMap<String, ExerciseProjection>,
    pub policy: VolumePolicy,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One declared-break record. A row with `cancels_break_id` set
/// is an audit record cancelling that break, never an interval
/// of its own; cancelled breaks neither reset the under-MEV
/// clock nor abstain the exposure report.
pub struct BreakRow {
    pub break_id: u64,
    /// ISO date the break starts.
    pub starts_on: String,
    /// ISO date the break ends (inclusive).
    pub ends_on: String,
    pub cancels_break_id: Option<u64>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One volume-exemption record: sets a safety/recovery rule
/// removed, credited against the named ledger group's weekly
/// target. `pattern` already names a ledger group, not a raw
/// taxonomy pattern; rows naming a group outside the ledger do
/// not move any target.
pub struct ExemptionRow {
    /// ISO date the exemption is effective.
    pub effective_on: String,
    pub pattern: String,
    pub sets: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One taxonomy exercise's volume/spinal classification.
///
/// `volume_target_key` is the pattern registry's configured key
/// for `pattern`. It is `None` when the exercise has no pattern,
/// and also when the pattern is unregistered — the two states
/// are told apart by `pattern` itself, and a derivation that
/// needs the key for an unregistered pattern rejects the
/// document rather than inventing a group. `spinal_cost` is the
/// taxonomy base cost only; the high-fatigue gate, excluded
/// patterns and policy cost overrides are applied by the
/// derivation, so no resolved cost is duplicated here.
pub struct ExerciseProjection {
    /// Display label, for structured attribution evidence.
    pub label: String,
    pub pattern: Option<String>,
    pub volume_target_key: Option<String>,
    pub primary_muscles: Vec<String>,
    /// Taxonomy boolean properties that hold, sorted.
    pub taxonomy_flags: Vec<String>,
    pub high_fatigue_spinal: bool,
    pub spinal_cost: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Resolved volume policy: every number and key list the volume
/// derivations judge from, supplied from YAML/profile resolution
/// and validated fail-fast in `prepare`. Nothing here has a
/// core-side default.
pub struct VolumePolicy {
    pub volume: VolumeLedgerPolicy,
    pub budget: BudgetPolicy,
    pub exposure: ExposurePolicy,
    pub spinal: SpinalPolicy,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Ledger coverage: whether an unobserved week in the landmark
/// window is unknown evidence or a real zero. An explicit
/// athlete choice, never inferred from a blank frame.
pub enum LedgerCoverage {
    Unknown,
    Complete,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Set accounting: direct sets only (`hard`), or direct plus
/// configured indirect credit (`effective`).
pub enum SetAccounting {
    Hard,
    Effective,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Weekly-ledger policy (volume YAML, profile-resolved): window,
/// coverage/accounting, indirect credit, landmarks in configured
/// order, the under-MEV window and the pattern-to-ledger-key
/// mapping. Ledger keys are derived from the ordered
/// `budget.weekly_target` rows; managed keys are those ledger
/// groups with a landmark, in ledger order. Every landmark must
/// be a ledger key.
pub struct VolumeLedgerPolicy {
    pub window_weeks: u32,
    pub ledger_coverage: LedgerCoverage,
    pub set_accounting: SetAccounting,
    pub indirect_by_group: Vec<IndirectCredit>,
    pub landmarks: Vec<LandmarkPolicy>,
    pub under_mev_weeks: u32,
    pub pattern_volume_keys: BTreeMap<String, String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Indirect credit one ledger group receives from another under
/// effective accounting. Entries and targets travel in
/// configured order: float accumulation follows that order.
pub struct IndirectCredit {
    pub group: String,
    pub targets: Vec<IndirectTarget>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One indirect-credit target and its per-set weight.
pub struct IndirectTarget {
    pub group: String,
    pub weight: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One group's volume landmarks, sets/week, in configured
/// order (the MRV trim reads groups in this order).
pub struct LandmarkPolicy {
    pub group: String,
    pub mev: f64,
    pub mav_low: f64,
    pub mav_high: f64,
    pub mrv: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Weekly-budget policy: per-group targets for both accounting
/// columns in ledger-key order, the accounting the weekly panel
/// judges by, and the budget's indirect-credit mapping. Band
/// tolerance/minimum travel in `constraints.volume`.
pub struct BudgetPolicy {
    pub weekly_target: Vec<GroupSets>,
    pub weekly_target_effective: Vec<GroupSets>,
    pub set_accounting: SetAccounting,
    pub indirect_by_group: Vec<IndirectCredit>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One ledger group's weekly target sets.
pub struct GroupSets {
    pub group: String,
    pub sets: f64,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Acute:chronic exposure policy (exposure YAML): windows,
/// hard-set effort ceiling, evidence gates and signal
/// thresholds. Trim guardrails travel in `trims.exposure`.
pub struct ExposurePolicy {
    pub acute_days: u32,
    pub chronic_days: u32,
    pub effort_max_rir: u32,
    pub min_sessions: u32,
    pub min_coverage: f64,
    pub high_ratio: f64,
    pub low_ratio: f64,
    pub gap_days: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Spinal-cost policy (PRG-SPINE-001 params with profile cost
/// overrides merged): per-exercise base costs and the patterns
/// whose work never counts. Cap and band factors travel in
/// `constraints.spinal`/`trims.spinal`.
pub struct SpinalPolicy {
    pub costs: BTreeMap<String, f64>,
    pub excluded_patterns: Vec<String>,
}

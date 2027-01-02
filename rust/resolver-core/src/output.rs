//! Output document: a valid assignment or a typed infeasibility.
//! Diagnostics are first-class: every
//! exclusion, the dwell ordering, search statistics and the quality-key
//! breakdown must be reconstructible from the output alone.
//!
//! P2 resolves selection, modifiers, loads, top-set structure, warm-ups,
//! volume ledger and time. Unknown e1RM yields a null load with
//! `needs_load_basis`, never an invented number.
//! Infeasibility is a successful output naming the hard constraint and
//! slot — the caller decides the fallback. It is never an error document.
//! Full reference: `rust/README.md`.

use serde::{Deserialize, Serialize};

use crate::input::{
    ContinuityBand, ContinuityBandStatus, DoseCeiling, E1rmBasis, ExposureGroupFact,
    ExposureSignal, LoadFact, Role, SpinalMixEntry, Suitability, UndulationLayer,
};
use crate::rir::{Rir, WorkingRir};
use crate::vbt::VbtCalibrationOut;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case", deny_unknown_fields)]
/// Output document, tagged by `status` in JSON.
pub enum ResolverOutput {
    Resolved {
        schema_version: u32,
        assignment: Vec<SlotAssignment>,
        /// Core-derived candidate facts the host adapter uses for
        /// conversion and provenance; not training decisions.
        adapter: Box<AdapterFacts>,
        /// Required patterns relaxed because only omitted slots could
        /// cover them (structural; consumers must not parse the
        /// warning message). Empty when nothing was relaxed.
        omitted_required_patterns: Vec<String>,
        volume_ledger: Vec<VolumeLedgerEntry>,
        time_estimate_minutes: f64,
        /// What is wrong with the session, if anything, and its
        /// figures (schema v33).
        verdict: Box<Verdict>,
        /// Exact load catalogue (schema v26, issue #137), present
        /// only when the request asked for one and derivation
        /// succeeded. Best effort: a catalogue failure leaves
        /// this `None`, states `load_catalogue_error`, and never
        /// fails the resolved plan.
        load_catalogue: Option<Box<crate::catalogue::LoadCatalogueOut>>,
        /// Typed catalogue failure when one was requested but
        /// could not be derived; `None` otherwise.
        load_catalogue_error: Option<crate::catalogue::CatalogueErrorOut>,
        diagnostics: Diagnostics,
        warnings: Vec<Warning>,
    },
    /// No valid assignment exists under the hard constraints. The caller
    /// decides the fallback (skip slot, relax, minimum session); the
    /// algorithm never quietly improvises.
    Infeasible {
        schema_version: u32,
        infeasibility: Infeasibility,
        diagnostics: Diagnostics,
        warnings: Vec<Warning>,
    },
}

/// The core's verdict and figures for one session (#157 C2, C4).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Verdict {
    /// Whether any constraint or suitability rating is recorded; unrecorded
    /// state is reported, never read as permission.
    pub athlete_state_recorded: bool,
    /// Items a hard constraint or a cannot-do rating forbids.
    pub vetoes: Vec<Veto>,
    /// Suitability ratings the athlete should see.
    pub warnings: Vec<String>,
    /// Why an item cannot be executed as printed, in item order.
    pub issues: Vec<Issue>,
    /// The week's spinal cost is over its cap.
    pub spinal_over_cap: bool,
    /// Planning estimate over the printed sets, rests and warm-ups.
    pub session_minutes: f64,
    /// Items at or below the automatic load-stack floor, worst first.
    pub load_stack: Vec<LoadStackItem>,
    /// Set-weighted intensity per slot id; absent when unknown.
    pub intensities: std::collections::BTreeMap<String, f64>,
}

/// One forbidden exercise and why.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Veto {
    pub exercise_id: String,
    pub reason: String,
}

/// One executability problem; the host words it from the item.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Issue {
    pub code: IssueCode,
    pub exercise_id: String,
    /// The effort window broken, for `rir_outside_window`.
    pub rir_window: Option<crate::input::RirWindow>,
}

/// Kinds of executability problem.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum IssueCode {
    NoLoad,
    LoadNotPositive,
    LoadNotExecutable,
    ErectorOnHingeDay,
    RirOutsideWindow,
}

/// One heavily reduced item.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LoadStackItem {
    pub exercise_id: String,
    pub factor: f64,
    pub reduction_pct: f64,
    pub components: Vec<String>,
}

/// Core-derived facts the host adapter needs to convert the resolved
/// assignment into its own model without re-deriving training facts.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AdapterFacts {
    /// Derived facts for every candidate in the input slots.
    pub candidates: Vec<CandidateFact>,
    /// The target calibration the core already computed for its
    /// load-adjustment component; the adapter uses it for plan and
    /// UI target stamping instead of recalibrating.
    pub vbt: VbtCalibrationOut,
}

/// The subset of one candidate's prepared facts conversion consumes.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
#[allow(clippy::struct_excessive_bools)] // independent facts, not a state machine
pub struct CandidateFact {
    /// Slot id.
    pub slot_id: String,
    /// Candidate exercise id.
    pub exercise_id: String,
    /// Core-derived suitability rating, or None when unrated.
    pub suitability: Option<Suitability>,
    /// Core-derived hard constraint veto.
    pub vetoed: bool,
    /// Pattern-registry disablement.
    pub pattern_disabled: bool,
    /// Active-injury hard exclusion.
    pub injury_excluded: bool,
    /// The slot is power work, or the exercise's movement pattern is:
    /// never load-progressed, judged by quality rather than RIR.
    pub power_work: bool,
    /// e1RM basis used by the core, when one exists.
    pub e1rm_basis: Option<E1rmBasis>,
    /// The typed load fact after core preparation.
    pub load_fact: LoadFact,
}

impl ResolverOutput {
    #[must_use]
    pub fn schema_version(&self) -> u32 {
        match self {
            Self::Resolved { schema_version, .. } | Self::Infeasible { schema_version, .. } => {
                *schema_version
            }
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Chosen exercise and prescription for one emitted slot.
pub struct SlotAssignment {
    /// Slot id.
    pub slot_id: String,
    /// Chosen exercise id.
    pub exercise_id: String,
    /// Working sets.
    pub sets: u32,
    /// Rep range low.
    pub reps_low: u32,
    /// Rep range high.
    pub reps_high: u32,
    /// RIR low.
    pub rir_low: Option<WorkingRir>,
    /// RIR high.
    pub rir_high: Option<WorkingRir>,
    /// Working load in kg. `None` means unknown (no e1RM basis); never invented.
    pub load_kg: Option<f64>,
    /// Why the load is unknown, when it is.
    pub load_unknown_reason: Option<String>,
    /// True when an e1RM-sourced slot has no usable basis: caller should
    /// prompt for a load basis. Session is still returned.
    pub needs_load_basis: bool,
    /// e1RM target after clean modifiers, kg; `None` without a basis.
    pub adjusted_e1rm_kg: Option<f64>,
    /// Effective RIR target after modifier RIR adds/floors.
    pub effective_rir: Option<WorkingRir>,
    /// Modifier reasons that moved (or bounded) this load, in apply order.
    pub modifier_reasons: Vec<String>,
    /// Final DUP scheme name applied to this slot, or `None` when
    /// DUP did not apply (power/forced/no plan). `reps_low/high`
    /// above are that scheme's reps; loads were solved at them.
    pub dup_scheme_name: Option<String>,
    /// Sets added by the under-MEV obligation (0 = none). `sets`
    /// above is the final prescribed count: template + under-MEV
    /// addition, then the deload set reduction when in scope. The
    /// volume ledger and time estimate use the final count.
    pub under_mev_added_sets: u32,
    /// Sets the accessory-only rescue fill added to this slot
    /// (schema v15; 0 outside the rescue). `sets` above is final:
    /// template + under-MEV + fill - capped, then reductions.
    pub accessory_fill_sets: u32,
    /// Sets the accessory per-slot cap removed from this slot, in
    /// the rescue or an explicit accessory-only session (template +
    /// under-MEV above the cap).
    pub accessory_capped_sets: u32,
    /// Injury-ceiling / per-lift / deload load reduction applied to
    /// this slot (schema v7, issue #96 PR A).
    pub load_reduction: LoadReduction,
    /// Final back-flare state for this item (schema v8; typed in
    /// v10, wire strings unchanged). Conversion stamps it on the
    /// item exactly as decided here.
    pub flare_state: FlareState,
    /// Erector-dose load ceiling applied to this item, when the
    /// dose branch ran (full flare): `load_kg` above already is
    /// the ceiling's load; conversion reads the typed ceiling to
    /// set the load basis (bodyweight vs external) and clear any
    /// unknown-load reason, per MOD-BACK-001.
    /// `None` = the dose branch did not run; a bodyweight dose is
    /// `Some(DoseCeiling::Bodyweight)`, never `Some(0.0)`.
    pub dose: Option<DoseCeiling>,
    /// The automatic load-stack cap raised this item back to the
    /// supplied floor (schema v8).
    pub load_stack_capped: bool,
    /// Warm-up ramp.
    pub warmups: Vec<WarmupSet>,
    /// Present only when a top-set structure applies to this slot.
    pub top_set: Option<TopSetBlock>,
    /// Velocity targets for the prescription as printed (schema v32);
    /// `None` when the calibration has none for it.
    pub velocity: Option<VelocityOut>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// The core's choice of velocity targets for one item.
pub struct VelocityOut {
    /// The lift is listed as unreliable, so no target is issued.
    pub withheld: bool,
    /// The leading target first, then one per other resolved rep count.
    pub targets: Vec<VelocityPick>,
    /// Allowed rep counts the calibration explains it could not cover.
    pub unavailable_reps: Vec<u32>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Which calibration frame a pick came from.
pub enum VelocityFrame {
    Recent,
    Full,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One chosen target: where it came from and the values to print.
pub struct VelocityPick {
    pub frame: VelocityFrame,
    pub scope: String,
    pub rep_count: u32,
    pub target_mps: f64,
    pub low_mps: Option<f64>,
    pub high_mps: Option<f64>,
    pub basis: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Final back-flare state for one item (schema v10 typed state;
/// wire strings unchanged from the v8 string field).
pub enum FlareState {
    /// No flare stage touched the item.
    None,
    /// Effort hold applied (or stands unreviewed on quality work).
    Hold,
    /// Reviewed by the flare stage and left unchanged.
    Reviewed,
    /// Erector dose ceiling applied.
    Dose,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One warm-up ramp rung.
pub struct WarmupSet {
    /// Load kg; `None` unknown, never invented.
    pub load_kg: Option<f64>,
    /// Reps.
    pub reps: u32,
    /// Always `Rir::WarmUp` (wire `"warm_up"`, schema v11): a
    /// ramp rung states its kind, so no consumer decodes a
    /// numeric sentinel to tell it from working volume. The
    /// stored RIR 6 marker (DEC-RIR-01/05) is stamped by the
    /// adapter at the storage boundary only.
    pub rir: Rir,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Outcome of top-set structuring for a slot.
pub enum TopSetStatus {
    Applied,
    NotApplicable,
    Fallback,
    Unsatisfied,
    BlockedByDesign,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// A group of sets sharing reps/RIR/load (top set or back-offs).
pub struct SetGroup {
    /// Working sets.
    pub sets: u32,
    /// Rep range low.
    pub reps_low: u32,
    /// Rep range high.
    pub reps_high: u32,
    /// RIR target.
    pub rir: Option<WorkingRir>,
    /// Load kg; `None` unknown, never invented.
    pub load_kg: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Top-set structure for a slot, or why it does not apply.
pub struct TopSetBlock {
    /// Top-set outcome.
    pub status: TopSetStatus,
    /// Machine-readable reason when not applied, e.g. `no_usable_load`.
    pub reason: Option<String>,
    /// Top-set block, if applicable.
    pub top_set: Option<SetGroup>,
    /// Back-off set groups.
    pub back_offs: Vec<SetGroup>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Ledger group position relative to its band.
pub enum BandPosition {
    Under,
    Within,
    Over,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Weekly volume accounting for one group.
pub struct VolumeLedgerEntry {
    /// Ledger group.
    pub group: String,
    /// Weekly target.
    pub target_sets: f64,
    /// Done before session.
    pub done_before_sets: f64,
    /// Sets this session.
    pub session_sets: f64,
    /// Total after session.
    pub after_sets: f64,
    /// Band low.
    pub band_low_sets: f64,
    /// Band high.
    pub band_high_sets: f64,
    /// Band position.
    pub position: BandPosition,
    /// Sets short of target after this session (0 when at/over target).
    pub deficit_sets: f64,
    /// Sets over target after this session (0 when at/under target).
    pub surplus_sets: f64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Structured warning; code first, prose second.
pub struct Warning {
    /// Machine-readable warning code.
    pub code: String,
    /// Human-readable message.
    pub message: String,
    /// Slot id.
    pub slot_id: Option<String>,
}

/// Which hard constraint made the session infeasible, and for which slot.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Infeasibility {
    /// Hard constraint that failed.
    pub constraint: InfeasibleConstraint,
    /// Slot id.
    pub slot_id: Option<String>,
    /// Detail for caller/diagnostics.
    pub detail: String,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum InfeasibleConstraint {
    NoEligibleCandidate,
    RequiredPatternUncovered,
    SpinalCap,
    ChooseOneUnsatisfiable,
    VolumeBand,
    TimeTarget,
    TopSetIntent,
    SearchBudgetExhausted,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// DUP outcome: what the core applied, per emitted slot.
pub struct UndulationOutcome {
    /// Cycle week resolved adapter-side.
    pub cycle_week: u32,
    /// Layer -> scheme plan, as supplied (configured order).
    pub plan: Vec<UndulationLayer>,
    /// Final scheme per emitted slot that undulated, template order.
    pub applied: Vec<DupApplied>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One slot's final DUP scheme.
pub struct DupApplied {
    pub slot_id: String,
    pub exercise_id: String,
    /// Layer the slot undulated on.
    pub layer: String,
    /// Final scheme name (fallback when `fallback_used`).
    pub scheme_name: String,
    pub reps_low: u32,
    pub reps_high: u32,
    /// The plan scheme was excluded for this exercise and the
    /// fallback scheme applied instead.
    pub fallback_used: bool,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Under-MEV outcome. `changes`/`exercise_ids`/`injury_blocked`
/// carry the documented note shapes; `blocked` additionally
/// records every under group that got no set and why (injury, no
/// eligible accessory, per-item ceiling, session time target) — a
/// hard obligation that cannot be met is documented, never silent.
pub struct UnderMevOutcome {
    /// At least one set was added.
    pub applied: bool,
    /// `group:exercise_id+added` per addition, sorted group order.
    pub changes: Vec<String>,
    /// Exercises that received sets, same order.
    pub exercise_ids: Vec<String>,
    /// Groups blocked by an active injury region where an eligible
    /// accessory existed (note contract).
    pub injury_blocked: Vec<UnderMevInjuryBlock>,
    /// Every under group that received no set, with its reason:
    /// `injury`, `no_eligible_accessory` or
    /// `time_target`.
    pub blocked: Vec<UnderMevBlock>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One injury-blocked under-MEV group (documented note shape).
pub struct UnderMevInjuryBlock {
    /// Landmark group key.
    pub key: String,
    /// Active region blocking added volume.
    pub region: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One under group that received no added set, and why.
pub struct UnderMevBlock {
    pub group: String,
    /// `injury` | `no_eligible_accessory` |
    /// `time_target`.
    pub reason: String,
    /// Blocking region when `reason` is `injury`.
    pub region: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Load reduction applied to one emitted slot (schema v7): the
/// injury-ceiling/per-lift factor and RIR bump, then the deload
/// ratio. `sets`/`effective_rir`/`load_kg` on the assignment already
/// include all of it; this block is the provenance conversion needs
/// for rationale refs, the cumulative load factor, and scaling a
/// load only the adapter can supply (double-progression/bodyweight/
/// unknown-basis reuse) by the core-decided `supplied_load_ratio`.
pub struct LoadReduction {
    /// Ceiling fact the band was read from (1.0 = none).
    pub injury_ceiling: f64,
    /// Band/step factor applied (1.0 = no reduction).
    pub factor: f64,
    /// RIR bump from the band/step (before the RIR cap).
    pub rir_bump: u32,
    /// Signed per-lift adjustment derived from the components.
    pub lift_adjustment: f64,
    /// The per-lift adjustment triggered its one step down.
    pub lift_triggered: bool,
    /// The applied deload decision covers this item (scope +
    /// essential gate), whether or not sets/load actually moved.
    pub deload_applied: bool,
    /// Load ratio the deload applied on top of prior reductions
    /// (1.0 when a prior factor was already at/below the deload
    /// multiplier — most restrictive wins, never multiplied).
    pub deload_load_ratio: f64,
    /// Combined ratio for a supplied-base load fact: adjustment
    /// factor, the Epley re-solve ratio for the RIR bump, and the
    /// deload ratio. Core-solved e1RM loads already include it and
    /// must not be scaled again.
    pub supplied_load_ratio: f64,
    /// Technique-throttle load ratio applied on top of the
    /// reductions above (schema v9; 1.0 = no technique cut).
    /// Already included in `supplied_load_ratio`; core-solved
    /// loads and groups already include it too.
    pub technique_ratio: f64,
    /// Cumulative load factor after the technique cap, when
    /// the throttle changed this item through its load branch:
    /// conversion stamps it as the item factor, exactly as the
    /// throttle recorded the target factor.
    pub technique_factor: Option<f64>,
    /// Continuity band this item fell in (schema v14), or `None`
    /// below the short cut-point / unknown gap.
    pub continuity_band: Option<ContinuityBand>,
    /// Continuity factor applied to this item (calibrated else
    /// fixed; 1.0 when no band). Core-solved loads already carry
    /// it in `adjusted_e1rm_kg`; supplied-base loads carry it
    /// in `supplied_load_ratio`, and conversion records it in the
    /// item load factor.
    pub continuity_factor: f64,
    /// The continuity factor came from calibration, not fixed.
    pub continuity_calibrated: bool,
    /// Rationale refs conversion stamps on the item, in apply order
    /// (`injury_ceiling:0.60`, `per_lift_adjustment:-0.200`,
    /// `MOD-DELOAD-001`, `MOD-GAP-001`).
    pub rationale_refs: Vec<String>,
}

impl Default for LoadReduction {
    fn default() -> Self {
        Self {
            injury_ceiling: 1.0,
            factor: 1.0,
            rir_bump: 0,
            lift_adjustment: 0.0,
            lift_triggered: false,
            deload_applied: false,
            deload_load_ratio: 1.0,
            supplied_load_ratio: 1.0,
            technique_ratio: 1.0,
            technique_factor: None,
            continuity_band: None,
            continuity_factor: 1.0,
            continuity_calibrated: false,
            rationale_refs: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Deload outcome (schema v23): the core-derived decision's
/// structured facts plus the arithmetic counters. No human
/// copy: the adapter composes the note/warning wording from
/// the trigger/scope/evidence facts.
pub struct DeloadOutcome {
    #[serde(flatten)]
    pub decision: crate::deload::DeloadDecisionFacts,
    pub set_reduction: u32,
    pub minimum_sets: u32,
    pub load_multiplier: f64,
    pub rir_add: u32,
    pub items_changed_sets: u32,
    pub items_changed_loads: u32,
    pub rir_capped: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Suggestion-only deload outcome (schema v23): the structured
/// scheduled event. No set, load or RIR changed; suggestion
/// copy is adapter-composed.
pub struct DeloadSuggestionOutcome {
    #[serde(flatten)]
    pub suggestion: crate::deload::DeloadSuggestionFacts,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Injury-ceiling / per-lift outcome for the winning assignment.
pub struct LoadAdjustmentOutcome {
    /// At least one item was reduced (factor < 1 or RIR bump > 0).
    pub applied: bool,
    /// At least one chosen item carried a ceiling below 1.0.
    pub injury_ceiling_applied: bool,
    /// Exercises the per-lift step actually lowered, template order.
    pub lift_reduced: Vec<String>,
    /// Per-lift note rows for the chosen items (documented
    /// `per_lift_adjustment` note shape), keyed by exercise id.
    pub per_lift: std::collections::BTreeMap<String, PerLiftOutcome>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One lift's adjustment row (documented note shape; values rounded per
/// the note contract).
pub struct PerLiftOutcome {
    pub exercise_id: String,
    pub adjustment: f64,
    pub triggered: bool,
    pub components: std::collections::BTreeMap<String, f64>,
    pub n_sets: u32,
    pub last_date: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Back-flare outcome: the documented `back_flare_review` note shape.
/// Lists are template order, judged before the trims (a held item
/// the spinal trim later removes was still held).
pub struct BackFlareOutcome {
    /// Exercises whose RIR the effort hold actually raised.
    pub held: Vec<String>,
    /// Hold/dose items reviewed and left unchanged.
    pub reviewed_unchanged: Vec<String>,
    /// Exercises whose erector dose actually changed.
    pub dose: Vec<String>,
}

#[derive(Debug, Clone, Default, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Automatic load-stack cap outcome (schema v8).
pub struct LoadStackOutcome {
    /// Supplied cumulative-factor floor in force.
    pub floor: f64,
    /// Exercises raised back to the floor, template order.
    pub capped: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Trim outcomes (schema v8), one per trim in apply order.
pub struct TrimOutcome {
    pub exposure: ExposureTrimOutcome,
    pub mrv: MrvTrimOutcome,
    pub spinal: SpinalTrimOutcome,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Exposure trim outcome; conversion renders the documented
/// `exposure_trim` note from it, omitting absent fields exactly
/// as the documented note shapes require.
pub struct ExposureTrimOutcome {
    pub enabled: bool,
    pub applied: bool,
    pub signal: Option<ExposureSignal>,
    pub ratio: Option<f64>,
    pub abstain: Vec<String>,
    /// `no_eligible_accessory` when high but nothing could trim.
    pub reason: Option<String>,
    pub trimmed: Vec<String>,
    pub groups: Vec<ExposureGroupFact>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// MRV volume-cap outcome (documented `volume_management` note).
pub struct MrvTrimOutcome {
    pub applied: bool,
    /// `cap_disabled` when the cap is off/unconfigured.
    pub reason: Option<String>,
    /// Sets removed per exercise, in trim order (group first
    /// appearance, then template order) so conversion can render
    /// the note dict in its documented insertion order.
    pub reductions: Vec<MrvReduction>,
    /// Warnings the cap emitted (over-MRV lines + the trim line).
    pub warning_count: u32,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One MRV reduction row.
pub struct MrvReduction {
    pub exercise_id: String,
    pub sets_removed: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Spinal trim outcome (documented `spinal_trim` note, plus
/// `removed_slots` so the checker can reconstruct the pre-trim
/// assignment the selection actually chose).
pub struct SpinalTrimOutcome {
    pub applied: bool,
    pub week: String,
    /// Week cost before any removal, when nothing was removed.
    pub cost: Option<f64>,
    pub cap: f64,
    /// `no_non_essential_spinal_work` | `essential_overage`.
    pub reason: Option<String>,
    pub removed: Vec<String>,
    pub removed_slots: Vec<RemovedSlot>,
    pub cost_before: Option<f64>,
    pub cost_after: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Final weekly spinal exposure for the emitted session
/// (schema v27, issue #153): the scaled cost of the ISO week
/// including this session's final sets, judged with the same
/// set/intensity band factors as the trim. The host renders its
/// descriptive spinal-cap block and `SPINAL_CAP` validation issue
/// from these facts; it never re-derives the week itself.
pub struct SpinalWeekOutcome {
    /// ISO week label of the session date.
    pub week: String,
    /// Scaled weekly cost: prior work plus this session's final
    /// exposures (one per distinct counting exercise).
    pub cost: f64,
    /// Effective weekly cap in force.
    pub cap: f64,
    /// Exposure composition of the week, exercise order.
    pub mix: Vec<SpinalMixEntry>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One assignment the spinal trim removed whole.
pub struct RemovedSlot {
    pub slot_id: String,
    pub exercise_id: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Technique-throttle outcome (schema v9): the documented
/// `technique_throttle` note shape. Lists are template
/// order, judged after the trims and before minimum/time fit
/// (an item a later stage removes was still throttled).
pub struct TechniqueOutcome {
    pub requested: bool,
    pub applied: bool,
    /// `applied` | `no_match` | `not_applicable` |
    /// `already_reduced`.
    pub status: String,
    pub reason: String,
    /// Null, one pattern string, or the sorted scope list.
    pub pattern: serde_json::Value,
    pub load_multiplier: f64,
    pub rir_floor: WorkingRir,
    pub changed: Vec<String>,
    pub load_not_reducible: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Minimum-session outcome (schema v9): the documented
/// `minimum_session` note shape, plus `removed_slots` so the
/// checker can reconstruct the pre-fit assignment. The
/// executability-gate refusal carries the smaller note shape
/// (`before_minutes`/`after_minutes`/`removed_sets`/
/// `removed_exercises` absent, as the gate note omits
/// them); conversion omits absent fields.
#[allow(clippy::struct_excessive_bools)] // wire note shape, flags read separately
pub struct MinimumOutcome {
    pub requested: bool,
    pub applied: bool,
    /// `applied` | `partial` | `already_short` | `unavailable`.
    pub status: String,
    pub reason: String,
    pub target_minutes: u32,
    pub include_main: bool,
    /// Explicit accessory-only shape (schema v24), echoed from
    /// the request facts so conversion can label the session
    /// without parsing the session-type name.
    pub accessories_only: bool,
    pub before_minutes: Option<f64>,
    pub after_minutes: Option<f64>,
    pub removed_sets: Option<u32>,
    pub removed_exercises: Option<Vec<String>>,
    pub removed_slots: Vec<RemovedSlot>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Time-fit outcome (schema v9): the documented `time_fit` note
/// shape (conversion adds `target_source`), plus
/// `removed_slots` for checker reconstruction.
#[allow(clippy::struct_excessive_bools)] // wire note shape, flags read separately
pub struct TimeFitOutcome {
    pub target_minutes: u32,
    pub before_minutes: f64,
    pub after_minutes: f64,
    pub applied: bool,
    pub target_met: bool,
    /// `applied` | `partial` | `already_within`.
    pub status: String,
    pub reason: String,
    pub removed_sets: u32,
    pub trimmed_accessory_sets: u32,
    pub trimmed_essential_sets: u32,
    pub removed_exercises: Vec<String>,
    pub removed_slots: Vec<RemovedSlot>,
    pub main_lifts_preserved: bool,
    pub main_lift_sets_reduced: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One band's calibration outcome (schema v14): the documented
/// `continuity_calibration` note row shape, so conversion renders
/// the note without a second derivation. `factor` is the effective
/// factor the core applied for the band (calibrated when applied,
/// else fixed); `fixed` states what calibration replaced or kept.
pub struct ContinuityBandOutcome {
    pub band: ContinuityBand,
    pub n: u32,
    pub median: Option<f64>,
    pub ci_low: Option<f64>,
    pub ci_high: Option<f64>,
    pub fixed: f64,
    pub factor: f64,
    pub status: ContinuityBandStatus,
    pub applied: bool,
    pub reason: String,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// The three band outcomes, named fields mirroring the input fact.
pub struct ContinuityBandOutcomes {
    pub short: ContinuityBandOutcome,
    pub medium: ContinuityBandOutcome,
    pub long: ContinuityBandOutcome,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One winning item continuity touched, template order, judged
/// before the trims (an item a trim later removes was still
/// amended). `bodyweight_set_loss` states the set the item lost
/// because its load cannot shed (factor below 1, no reducible
/// load); the final `sets` already include it.
pub struct ContinuityItemOutcome {
    pub slot_id: String,
    pub exercise_id: String,
    pub band: ContinuityBand,
    pub gap_days: u32,
    pub factor: f64,
    pub calibrated: bool,
    pub rir_add: u32,
    pub bodyweight_set_loss: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Continuity outcome (schema v14): calibration band rows in the
/// documented note shape plus the items continuity amended, so
/// the note and MOD-GAP-001 warning are reconstructible from
/// output alone. Always present: an unobserved calibration states
/// its insufficient bands rather than disappearing.
pub struct ContinuityOutcome {
    pub n_total: u32,
    /// At least one band's calibrated factor replaced fixed.
    pub applied: bool,
    pub confidence: f64,
    pub note: String,
    pub bands: ContinuityBandOutcomes,
    pub items: Vec<ContinuityItemOutcome>,
}

impl Default for ContinuityOutcome {
    /// Placeholder for `Diagnostics::empty` (test helper): no
    /// calibration observed, no items. Production outcomes are
    /// built from the input fact, never from this default.
    fn default() -> Self {
        fn band(band: ContinuityBand, fixed: f64) -> ContinuityBandOutcome {
            ContinuityBandOutcome {
                band,
                n: 0,
                median: None,
                ci_low: None,
                ci_high: None,
                fixed,
                factor: fixed,
                status: ContinuityBandStatus::Insufficient,
                applied: false,
                reason: String::new(),
            }
        }
        Self {
            n_total: 0,
            applied: false,
            confidence: 0.0,
            note: String::new(),
            bands: ContinuityBandOutcomes {
                short: band(ContinuityBand::Short, 1.0),
                medium: band(ContinuityBand::Medium, 1.0),
                long: band(ContinuityBand::Long, 1.0),
            },
            items: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// First-class diagnostics: exclusions, dwell ordering, search
/// statistics and quality-key breakdown.
pub struct Diagnostics {
    /// Every exclusion with reason.
    pub exclusions: Vec<Exclusion>,
    /// Dwell order per slot.
    pub dwell_ordering: Vec<DwellOrdering>,
    /// Search statistics.
    pub search: SearchStats,
    /// Present for a resolved assignment; `None` otherwise.
    pub quality_key: Option<QualityKeyBreakdown>,
    /// Slot ids in the order the search assigned them:
    /// most-constrained-first (fewest dwell-ordered candidates), ties by
    /// template order. A choose-one group appears once, named by its
    /// group id, because the group is one search unit. Skipped empty
    /// non-essential units are not searched and do not appear.
    pub search_order: Vec<String>,
    /// DUP outcome for the winning assignment (schema v6): cycle
    /// week, plan and the final scheme per emitted slot. `None`
    /// when DUP did not apply this session (or infeasible).
    pub undulation: Option<UndulationOutcome>,
    /// Under-MEV outcome (schema v6): applied changes, injury blocks
    /// and every other documented block, so the documented notes are
    /// reconstructible from output alone.
    pub under_mev: UnderMevOutcome,
    /// Deload outcome (schema v23): the core-derived applied
    /// decision's structured facts and arithmetic counters, or
    /// `None` when no deload was applied (or infeasible).
    pub deload: Option<DeloadOutcome>,
    /// Presentable scheduled deload recorded suggestion-only
    /// (schema v23), or `None` (or infeasible).
    pub deload_suggestion: Option<DeloadSuggestionOutcome>,
    /// Structured deload trigger evaluation (schema v23),
    /// including a failed reactive evaluation. Always present:
    /// a failure is a non-blocking diagnostic, never a silent
    /// negative, and it survives infeasibility for other
    /// reasons.
    pub deload_evaluation: Option<crate::deload::DeloadEvaluation>,
    /// Injury-ceiling / per-lift outcome (schema v7): warning pieces
    /// and the per-lift note rows for the chosen items.
    pub load_adjustment: LoadAdjustmentOutcome,
    /// Back-flare outcome (schema v8): held/reviewed/dose exercise
    /// lists in template order (the documented `back_flare_review`
    /// note shape), or `None` when no flare was recorded (or
    /// infeasible).
    pub back_flare: Option<BackFlareOutcome>,
    /// Automatic load-stack cap outcome (schema v8): the supplied
    /// floor and the exercises raised back to it, template order.
    pub load_stack: LoadStackOutcome,
    /// Exposure/MRV/spinal trim outcomes (schema v8), in the
    /// Documented note shapes. `None` only when infeasible: a resolved
    /// session always states what the trims did, including
    /// disabled/no-op outcomes.
    pub trims: Option<TrimOutcome>,
    /// Final weekly spinal exposure of the emitted session
    /// (schema v27). `None` only when infeasible.
    pub spinal_week: Option<SpinalWeekOutcome>,
    /// Technique-throttle outcome (schema v9), or `None` when
    /// not requested (or infeasible).
    pub technique: Option<TechniqueOutcome>,
    /// Minimum-session outcome (schema v9), or `None` when
    /// not requested (or infeasible).
    pub minimum: Option<MinimumOutcome>,
    /// Time-fit outcome (schema v9): always present on a
    /// resolved session except a forced substitution/addition
    /// document, whose shape is already fixed; `None` when
    /// infeasible.
    pub time_fit: Option<TimeFitOutcome>,
    /// Continuity calibration + amended items (schema v14).
    pub continuity: ContinuityOutcome,
    /// Accessory-only rescue outcome (schema v15): always
    /// present, `applied` false on an ordinary session, so the
    /// omission/fill decision is reconstructible from output.
    pub accessory_only: AccessoryOnlyOutcome,
    /// The shape of an explicit accessory-only session (schema v30),
    /// or `None` for any other session (or infeasible).
    pub accessory_shape: Option<AccessoryShapeOutcome>,
    /// Missing-data limitations that applied to the winning assignment
    /// (or, when infeasible, to the search as a whole), as
    /// `code:slot_id` strings. Missing data is neutral, and each
    /// neutral reading is named here rather than hidden.
    pub limitations: Vec<String>,
}

impl Diagnostics {
    #[must_use]
    pub fn empty() -> Self {
        Self {
            exclusions: Vec::new(),
            dwell_ordering: Vec::new(),
            search: SearchStats {
                nodes_visited: 0,
                assignments_evaluated: 0,
                node_budget: 0,
                budget_bound: false,
                exhaustive: false,
                pruned_spinal: 0,
                pruned_required_pattern: 0,
                pruned_bound: 0,
            },
            quality_key: None,
            search_order: Vec::new(),
            undulation: None,
            under_mev: UnderMevOutcome::default(),
            deload: None,
            deload_suggestion: None,
            deload_evaluation: None,
            load_adjustment: LoadAdjustmentOutcome::default(),
            back_flare: None,
            load_stack: LoadStackOutcome::default(),
            trims: None,
            spinal_week: None,
            technique: None,
            minimum: None,
            time_fit: None,
            continuity: ContinuityOutcome::default(),
            accessory_only: AccessoryOnlyOutcome::default(),
            accessory_shape: None,
            limitations: Vec::new(),
        }
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.exclusions.is_empty()
            && self.dwell_ordering.is_empty()
            && self.search.nodes_visited == 0
            && self.search.assignments_evaluated == 0
            && self.quality_key.is_none()
            && self.search_order.is_empty()
            && self.limitations.is_empty()
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Accessory-only rescue status (schema v15).
pub enum AccessoryOnlyStatus {
    /// A main lift was eligible (or the rescue is disabled):
    /// ordinary session, nothing omitted by the rescue.
    NotApplied,
    /// Rescue applied and the fill reached the target estimate
    /// (or the base session already met it).
    Applied,
    /// Rescue applied; caps stopped the fill short of target.
    Partial,
    /// No eligible main lift and no feasible accessory session:
    /// typed infeasibility, never a silent empty session.
    Infeasible,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Fill sets added to one slot by the accessory-only rescue.
pub struct AccessoryFillEntry {
    pub slot_id: String,
    pub added_sets: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// What the core kept of the accessory pool (schema v30).
pub struct AccessoryShapeOutcome {
    pub target_minutes: u32,
    /// Estimate of the whole pool at its planned sets.
    pub before_minutes: f64,
    /// Estimate of the kept slots after the cap and fill, before any
    /// reduction: what the note states when the minimum stage cannot
    /// run.
    pub after_minutes: f64,
    /// Kept slot ids, template order.
    pub retained_slot_ids: Vec<String>,
    /// Dropped slot ids, template order.
    pub omitted_slot_ids: Vec<String>,
    /// Pool sets that did not make the session, net of the fill.
    pub removed_sets: u32,
    /// Sets the fill added to reach the target.
    pub added_sets: u32,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Accessory-only rescue outcome (schema v15, issue #105).
/// `target_minutes` is the effective fill target: the YAML
/// rescue target, shortened by a requested minimum or the
/// required time target when either is smaller.
pub struct AccessoryOnlyOutcome {
    pub applied: bool,
    pub status: AccessoryOnlyStatus,
    /// Main slot (or choose-one group) whose empty pool triggered
    /// the rescue; `None` when not applied.
    pub main_slot_id: Option<String>,
    /// Essential slots omitted by the rescue, template order.
    pub omitted_essential_slot_ids: Vec<String>,
    pub target_minutes: u32,
    /// Fill estimate before/after adding sets (minimum-session
    /// estimate constants), one-decimal minutes.
    pub before_minutes: f64,
    pub after_minutes: f64,
    pub added_sets: u32,
    pub capped_sets: u32,
    pub filled: Vec<AccessoryFillEntry>,
}

impl Default for AccessoryOnlyOutcome {
    fn default() -> Self {
        Self {
            applied: false,
            status: AccessoryOnlyStatus::NotApplied,
            main_slot_id: None,
            omitted_essential_slot_ids: Vec::new(),
            target_minutes: 0,
            before_minutes: 0.0,
            after_minutes: 0.0,
            added_sets: 0,
            capped_sets: 0,
            filled: Vec::new(),
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One excluded candidate and why.
pub struct Exclusion {
    /// Slot id.
    pub slot_id: String,
    /// Chosen exercise id.
    pub exercise_id: String,
    /// Machine-readable reason.
    pub reason: ExclusionReason,
    /// Detail for caller/diagnostics.
    pub detail: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
/// Hard-eligibility exclusion reason.
pub enum ExclusionReason {
    PatternNotPermitted,
    PatternDisabled,
    ConstraintVeto,
    InjuryExcluded,
    CannotDo,
    WillDo,
    FeelsBad,
    Unrated,
    DwellCap,
}

impl ExclusionReason {
    /// Wire/output label, matching the serde name.
    #[must_use]
    pub fn as_str(self) -> &'static str {
        match self {
            Self::PatternNotPermitted => "pattern_not_permitted",
            Self::PatternDisabled => "pattern_disabled",
            Self::ConstraintVeto => "constraint_veto",
            Self::InjuryExcluded => "injury_excluded",
            Self::CannotDo => "cannot_do",
            Self::WillDo => "will_do",
            Self::FeelsBad => "feels_bad",
            Self::Unrated => "unrated",
            Self::DwellCap => "dwell_cap",
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Eligible candidates in dwell order for one slot, with the draw that
/// produced the order, so the ordering is reconstructible from output.
pub struct DwellOrdering {
    /// Slot id.
    pub slot_id: String,
    /// Candidates in dwell order (first = most preferred by dwell, rank
    /// 0). Pattern classes keep first-appearance order; the weighted
    /// draw only reorders within a pattern class.
    pub entries: Vec<DwellEntry>,
    /// Base seed actually used for the draw. When settings pinned a
    /// seed this is that seed; otherwise it is the free draw's seed,
    /// reported so the ordering can be reproduced by pinning it.
    pub seed_used: Option<u64>,
    /// Every eligible candidate was at the dwell cap, so the pool was
    /// kept whole (with a `dwell_all_at_cap` warning).
    pub all_at_cap: bool,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One candidate's dwell draw: weight, key and resulting rank.
pub struct DwellEntry {
    /// Exercise id.
    pub exercise_id: String,
    /// Pattern class the draw was confined to, if classified.
    pub pattern: Option<String>,
    /// Dwell counter at draw time.
    pub dwell_count: u32,
    /// Sampling weight: exploration floor plus the bounded dwell
    /// factor, folded down for the slot's last choice.
    pub weight: f64,
    /// Weighted-sampling key `u^(1/weight)`; higher ranks earlier
    /// within the pattern class.
    pub draw_key: f64,
    /// This candidate was the slot's last choice, so its weight was
    /// folded down by the exploration probability.
    pub last_choice: bool,
    /// Position in the slot's dwell order, 0-based. Rank cost sums this.
    pub rank: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Search effort and whether budget bound it.
pub struct SearchStats {
    /// Search nodes visited.
    pub nodes_visited: u64,
    /// Complete assignments evaluated.
    pub assignments_evaluated: u64,
    /// Budget in force.
    pub node_budget: u64,
    /// The node budget stopped the search before it exhausted the space.
    pub budget_bound: bool,
    /// The search space was fully explored (within hard-constraint pruning).
    pub exhaustive: bool,
    /// Partial assignments pruned because the running scaled
    /// spinal total would exceed the cap (or a chosen candidate's
    /// spinal cost is unknown, so feasibility cannot be proved).
    pub pruned_spinal: u64,
    /// Partial assignments pruned because required-pattern coverage by
    /// distinct slots had become impossible.
    pub pruned_required_pattern: u64,
    /// Partial assignments pruned by lexicographic bounding: even the
    /// optimistic band/top-set prefix (or, on a prefix tie, the
    /// optimistic role-class vector) could not beat the best-so-far.
    pub pruned_bound: u64,
}

/// Lexicographic quality key, component by component, in comparison order.
/// There is no composite score; this is the whole comparison, made visible.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Lexicographic quality key in comparison order; no composite score.
pub struct QualityKeyBreakdown {
    /// Inside volume band.
    pub band_inside: bool,
    /// `None` when top-set intent is off / not applicable.
    pub top_set_intent_satisfied: Option<bool>,
    /// Per-slot role classes.
    pub role_classes: Vec<RoleClassEntry>,
    /// Symmetric volume error inside the band; `None` when not computable.
    pub volume_error: Option<f64>,
    /// Minutes over target.
    pub time_over_target_minutes: f64,
    /// Active-region injury load, 0-1; `None` when no region is active.
    pub injury_load: Option<f64>,
    /// Warnings emitted.
    pub warning_count: u32,
    /// Sum of dwell ranks; final tie-break component before stable order.
    pub rank_cost: u64,
    /// Weekly spinal total after this session, scaled units:
    /// `spent` plus one base cost per distinct chosen exercise.
    pub spinal_total: f64,
    /// Total weekly volume after this session over the constrained
    /// groups (the band-gate total).
    pub volume_total_after_sets: f64,
    /// Estimated session minutes (scheme sets/rest plus warm-up
    /// allowance); the time-over component derives from this.
    pub time_estimate_minutes: f64,
    /// Emitted `slot_id=exercise_id` pairs in template order: the
    /// stable-order tie-break, smaller wins.
    pub stable_order: Vec<String>,
    /// Missing-data limitations for this assignment, `code:slot_id`.
    pub limitations: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// Role-quality classes for one slot.
pub struct RoleClassEntry {
    /// Slot id.
    pub slot_id: String,
    /// Slot role.
    pub role: Role,
    /// Criterion classes in configured comparison order. Higher is better;
    /// missing data is the neutral class, never a guess.
    pub criteria: Vec<CriterionClass>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
/// One criterion ordinal class; higher is better.
pub struct CriterionClass {
    /// Criterion name.
    pub criterion: String,
    /// Ordinal class; higher better.
    pub class: i32,
}

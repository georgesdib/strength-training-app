//! Output document: a valid assignment, a typed infeasibility, or (P0 only)
//! an explicit not-implemented marker. Diagnostics are first-class: every
//! exclusion, the dwell ordering, search statistics and the quality-key
//! breakdown must be reconstructible from the output alone.

use serde::{Deserialize, Serialize};

use crate::input::Role;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "status", rename_all = "snake_case", deny_unknown_fields)]
pub enum ResolverOutput {
    Resolved {
        schema_version: u32,
        assignment: Vec<SlotAssignment>,
        volume_ledger: Vec<VolumeLedgerEntry>,
        time_estimate_minutes: f64,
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
    /// P0 placeholder: the schema is real, the algorithm is not yet.
    /// Diagnostics are empty by construction.
    NotImplemented {
        schema_version: u32,
        /// Phase that will implement resolution, e.g. `P1`.
        phase: String,
        message: String,
        diagnostics: Diagnostics,
        warnings: Vec<Warning>,
    },
}

impl ResolverOutput {
    #[must_use]
    pub fn schema_version(&self) -> u32 {
        match self {
            Self::Resolved { schema_version, .. }
            | Self::Infeasible { schema_version, .. }
            | Self::NotImplemented { schema_version, .. } => *schema_version,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SlotAssignment {
    pub slot_id: String,
    pub exercise_id: String,
    pub sets: u32,
    pub reps_low: u32,
    pub reps_high: u32,
    pub rir_low: Option<u32>,
    pub rir_high: Option<u32>,
    /// Working load in kg. `None` means unknown (no e1RM basis); never invented.
    pub load_kg: Option<f64>,
    /// Why the load is unknown, when it is.
    pub load_unknown_reason: Option<String>,
    pub warmups: Vec<WarmupSet>,
    /// Present only when a top-set structure applies to this slot.
    pub top_set: Option<TopSetBlock>,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct WarmupSet {
    pub load_kg: Option<f64>,
    pub reps: u32,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TopSetStatus {
    Applied,
    NotApplicable,
    Fallback,
    Unsatisfied,
    BlockedByDesign,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SetGroup {
    pub sets: u32,
    pub reps_low: u32,
    pub reps_high: u32,
    pub rir: Option<u32>,
    pub load_kg: Option<f64>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct TopSetBlock {
    pub status: TopSetStatus,
    /// Machine-readable reason when not applied, e.g. `no_usable_load`.
    pub reason: Option<String>,
    pub top_set: Option<SetGroup>,
    pub back_offs: Vec<SetGroup>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BandPosition {
    Under,
    Within,
    Over,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VolumeLedgerEntry {
    pub group: String,
    pub target_sets: f64,
    pub done_before_sets: f64,
    pub session_sets: f64,
    pub after_sets: f64,
    pub band_low_sets: f64,
    pub band_high_sets: f64,
    pub position: BandPosition,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Warning {
    pub code: String,
    pub message: String,
    pub slot_id: Option<String>,
}

/// Which hard constraint made the session infeasible, and for which slot.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Infeasibility {
    pub constraint: InfeasibleConstraint,
    pub slot_id: Option<String>,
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

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Diagnostics {
    pub exclusions: Vec<Exclusion>,
    pub dwell_ordering: Vec<DwellOrdering>,
    pub search: SearchStats,
    /// Present for a resolved assignment; `None` otherwise.
    pub quality_key: Option<QualityKeyBreakdown>,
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
            },
            quality_key: None,
        }
    }

    #[must_use]
    pub fn is_empty(&self) -> bool {
        self.exclusions.is_empty()
            && self.dwell_ordering.is_empty()
            && self.search.nodes_visited == 0
            && self.search.assignments_evaluated == 0
            && self.quality_key.is_none()
    }
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Exclusion {
    pub slot_id: String,
    pub exercise_id: String,
    pub reason: ExclusionReason,
    pub detail: Option<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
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

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DwellOrdering {
    pub slot_id: String,
    /// Eligible candidates in dwell order (first = most preferred by dwell).
    pub ordered_exercise_ids: Vec<String>,
    /// Seed actually used for the draw, when one was pinned in settings.
    pub seed_used: Option<u64>,
    /// Every candidate was at the dwell cap, so the pool was kept whole.
    pub all_at_cap: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SearchStats {
    pub nodes_visited: u64,
    pub assignments_evaluated: u64,
    pub node_budget: u64,
    /// The node budget stopped the search before it exhausted the space.
    pub budget_bound: bool,
    /// The search space was fully explored (within hard-constraint pruning).
    pub exhaustive: bool,
}

/// Lexicographic quality key, component by component, in comparison order.
/// There is no composite score; this is the whole comparison, made visible.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct QualityKeyBreakdown {
    pub band_inside: bool,
    /// `None` when top-set intent is off / not applicable.
    pub top_set_intent_satisfied: Option<bool>,
    pub role_classes: Vec<RoleClassEntry>,
    /// Symmetric volume error inside the band; `None` when not computable.
    pub volume_error: Option<f64>,
    pub time_over_target_minutes: f64,
    /// Active-region injury load, 0-1; `None` when no region is active.
    pub injury_load: Option<f64>,
    pub warning_count: u32,
    pub rank_cost: u64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RoleClassEntry {
    pub slot_id: String,
    pub role: Role,
    /// Criterion classes in configured comparison order. Higher is better;
    /// missing data is the neutral class, never a guess.
    pub criteria: Vec<CriterionClass>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CriterionClass {
    pub criterion: String,
    pub class: i32,
}

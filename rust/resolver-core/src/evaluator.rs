//! Evaluator: hard feasibility first, then the lexicographic hierarchy.
//!
//! There is no composite score anywhere in this module. A complete
//! assignment is first checked against the hard constraints
//! (scaled spinal cap, required-pattern coverage by distinct
//! slots; pool containment, eligibility and choose-one structure are
//! guaranteed by search construction and re-checked in `resolve`).
//! Feasible assignments compare by [`QualityKey`], a typed key with
//! derived `Ord` whose field order *is* the hierarchy of
//! `RESOLVER-ALGORITHM.md` §6, so inserting a criterion in the wrong
//! place is a visible type change:
//!
//! 1. volume band gate (inside beats outside, always);
//! 2. top-set intent (a required-but-unsatisfied intent ranks below
//!    every satisfied/neutral one; preferred fallback is not
//!    penalised);
//! 3. role-quality classes, main then secondary then accessory
//!    ([`crate::role_quality`]);
//! 4. volume closeness (symmetric per-group error over targets);
//! 5. recovery/practicality: time over target, then active-region
//!    injury load, then assignment warning count;
//! 6. rank cost (sum of each candidate's dwell rank), then the seeded assignment
//!    tie-break (issue #113 stage 3), then canonical assignment order
//!    only after an exact hash tie.
//!
//! No additive score fallback (per RESOLVER-ALGORITHM.md): rank cost,
//! the seeded tie key and canonical order are the honest final
//! tie-breaks. The seeded key is recomputable from the reported
//! session seed and the canonical assignment signature. Float components are
//! quantised to integer micro-units inside the key so `Ord` is total
//! and exact; the breakdown carries the unquantised values. Missing
//! data is neutral with a recorded limitation, never optimistic:
//! an unknown spinal cost cannot prove feasibility, an unknown
//! top-set fact neither satisfies nor violates intent, and a missing
//! volume band does not manufacture an inside-band claim without
//! naming the limitation.

use std::cmp::Reverse;
use std::collections::BTreeMap;

use crate::dwell;
use crate::input::{
    Candidate, DemandLevel, LoadFactKind, LoadUnknownReason, ResolverInput, Role, TopSetIntent,
};
use crate::loads::epley_fraction;
use crate::output::{
    Infeasibility, InfeasibleConstraint, QualityKeyBreakdown, RoleClassEntry, UnderMevOutcome,
    Warning,
};
use crate::programme::{self, UnderMevPlan};
use crate::role_quality::{self, Chosen};

/// The core's one float-comparison tolerance. Mechanism, not
/// policy: it absorbs representation error only and is far below
/// any policy quantity (a set, an increment, a spinal-cost unit,
/// a factor step), so no comparison outcome a supplied constant
/// could move is decided by it. It is deliberately not YAML:
/// a configurable tolerance would let config change arithmetic
/// identity (when two supplied factors count as equal) without
/// changing any policy value. Every module compares through
/// this constant; a bare `1e-9` literal elsewhere is a bug.
pub const EPSILON: f64 = 1e-9;

/// Band gate: outside ranks below inside, unconditionally.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum BandGate {
    Outside,
    Inside,
}

/// Top-set gate: only a required intent left unsatisfied is penalised.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum TopSetGate {
    RequiredUnsatisfied,
    NeutralOrSatisfied,
}

/// Role classes flattened per role in template-slot order, criteria in
/// configured order, role vectors in the supplied `role_priority`
/// order. Derived `Ord` compares role vectors in that order,
/// lexicographically within each.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub struct RoleClasses {
    pub ordered: Vec<Vec<i32>>,
}

impl RoleClasses {
    /// Empty vectors in the input's supplied role-priority order
    /// (unknown/missing roles appended in canonical order).
    #[must_use]
    pub fn empty(input: &ResolverInput) -> Self {
        Self {
            ordered: vec![Vec::new(); role_order(input).len()],
        }
    }

    /// Empty role vectors using an already-computed role order.
    #[must_use]
    pub(crate) fn empty_for_order(order: &[Role]) -> Self {
        Self {
            ordered: vec![Vec::new(); order.len()],
        }
    }

    /// Extend the vector for `role` (power has none).
    pub fn extend(&mut self, input: &ResolverInput, role: Role, values: Vec<i32>) {
        if let Some(index) = role_index(input, role) {
            self.ordered[index].extend(values);
        }
    }

    /// Append one class to the role at a precomputed index.
    pub(crate) fn push_at(&mut self, index: Option<usize>, value: i32) {
        if let Some(index) = index {
            self.ordered[index].push(value);
        }
    }
}

/// Roles in supplied priority order; canonical roles missing from the
/// list are appended, unknown names ignored.
#[must_use]
pub fn role_order(input: &ResolverInput) -> Vec<Role> {
    let mut order: Vec<Role> = Vec::new();
    for name in &input.settings.role_quality.role_priority {
        let role = match name.as_str() {
            "main" => Some(Role::Main),
            "secondary" => Some(Role::Secondary),
            "accessory" => Some(Role::Accessory),
            _ => None,
        };
        if let Some(role) = role {
            if !order.contains(&role) {
                order.push(role);
            }
        }
    }
    for role in [Role::Main, Role::Secondary, Role::Accessory] {
        if !order.contains(&role) {
            order.push(role);
        }
    }
    order
}

fn role_index(input: &ResolverInput, role: Role) -> Option<usize> {
    role_order(input).iter().position(|&r| r == role)
}

/// The typed lexicographic quality key. Greater is better; field
/// order is the hierarchy. `Reverse` marks lower-is-better components.
/// No field is a weighted sum of signals — rank cost is a tie-break
/// over dwell ranks only, after every principled component.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub struct QualityKey {
    pub band: BandGate,
    pub top_set: TopSetGate,
    pub role_classes: RoleClasses,
    /// Volume error in micro-units; `None` (not computable) sorts as
    /// a fixed neutral position — it is constant across assignments
    /// for one input, so it can never decide a comparison unfairly.
    pub volume_error_micro: Reverse<Option<i64>>,
    pub time_over_micro: Reverse<i64>,
    /// Injury load in micro-units; `None` when no region is active or
    /// computable, likewise constant across one input's assignments.
    pub injury_load_micro: Reverse<Option<i64>>,
    pub warning_count: Reverse<u32>,
    pub rank_cost: Reverse<u64>,
    /// Seeded assignment tie key; smaller hash wins.
    pub seeded_tie: Reverse<u64>,
    /// Canonical `slot_id=exercise_id` pairs, sorted; smaller wins.
    /// Only reached after an exact seeded-hash tie.
    pub stable_order: Reverse<Vec<String>>,
}

/// The quality key without its final stable-order tie-break: the
/// search hot path compares cores first and only materialises stable
/// order on an exact tie. Field order is the same hierarchy as
/// [`QualityKey`]; [`KeyCore::into_quality_key`] appends the
/// tie-break, so the two can never drift apart.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub struct KeyCore {
    pub band: BandGate,
    pub top_set: TopSetGate,
    pub role_classes: RoleClasses,
    pub volume_error_micro: Reverse<Option<i64>>,
    pub time_over_micro: Reverse<i64>,
    pub injury_load_micro: Reverse<Option<i64>>,
    pub warning_count: Reverse<u32>,
    pub rank_cost: Reverse<u64>,
    pub seeded_tie: Reverse<u64>,
}

impl KeyCore {
    /// Append the canonical stable-order tie-break (sorted
    /// `slot_id=exercise_id` pairs; smaller wins) to form the full key.
    #[must_use]
    pub fn into_quality_key(self, stable_order: Vec<String>) -> QualityKey {
        QualityKey {
            band: self.band,
            top_set: self.top_set,
            role_classes: self.role_classes,
            volume_error_micro: self.volume_error_micro,
            time_over_micro: self.time_over_micro,
            injury_load_micro: self.injury_load_micro,
            warning_count: self.warning_count,
            rank_cost: self.rank_cost,
            seeded_tie: self.seeded_tie,
            stable_order: Reverse(stable_order),
        }
    }
}

/// Per-input evaluator facts computed once and reused across the
/// many assignments search evaluates: the configured criterion order
/// per role (unknown names already filtered by
/// [`role_quality::criteria_for`]; their limitations are recorded
/// once, for the winning assignment, by [`evaluate`]).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Prepared {
    main: Vec<String>,
    secondary: Vec<String>,
    accessory: Vec<String>,
    role_order: Vec<Role>,
    /// Session seed for the seeded assignment tie-break.
    seed: u64,
}

impl Prepared {
    #[must_use]
    pub fn new(input: &ResolverInput, seed: u64) -> Self {
        Self {
            main: role_quality::criteria_for(input, Role::Main).0,
            secondary: role_quality::criteria_for(input, Role::Secondary).0,
            accessory: role_quality::criteria_for(input, Role::Accessory).0,
            role_order: role_order(input),
            seed,
        }
    }

    /// Configured criterion order for a role (empty for power).
    #[must_use]
    pub fn criteria(&self, role: Role) -> &[String] {
        match role {
            Role::Main => &self.main,
            Role::Secondary => &self.secondary,
            Role::Accessory => &self.accessory,
            Role::Power => &[],
        }
    }

    /// Precomputed supplied role-priority order.
    #[must_use]
    pub(crate) fn role_order(&self) -> &[Role] {
        &self.role_order
    }

    /// Position of a role in the supplied role-priority order.
    #[must_use]
    pub(crate) fn role_index(&self, role: Role) -> Option<usize> {
        self.role_order
            .iter()
            .position(|&candidate| candidate == role)
    }
}

/// A feasible assignment's evaluation: key, breakdown and the
/// accounting the output document needs.
#[derive(Debug, Clone, PartialEq)]
pub struct Evaluation {
    pub key: QualityKey,
    pub breakdown: QualityKeyBreakdown,
    /// Post-session volume per constrained group.
    pub volume_after: BTreeMap<String, f64>,
    /// This session's sets per constrained group (under-MEV
    /// additions included).
    pub session_sets: BTreeMap<String, f64>,
    /// Under-MEV added sets per assignment position.
    pub under_mev_added: Vec<u32>,
    /// Under-MEV documented outcome.
    pub under_mev: UnderMevOutcome,
    /// Assignment-specific warnings (counted in the key).
    pub warnings: Vec<Warning>,
}

#[allow(clippy::cast_possible_truncation)]
fn micro(value: f64) -> i64 {
    (value * 1_000_000.0).round() as i64
}

/// Session sets per constrained volume group. Sets whose candidate
/// has no volume-target key, or a key with no constrained group,
/// count towards no group (and are named as limitations elsewhere).
#[must_use]
pub fn session_sets(input: &ResolverInput, assignment: &[Chosen<'_>]) -> BTreeMap<String, f64> {
    let plan = programme::under_mev_plan(
        input,
        assignment,
        base_time_estimate_minutes(input, assignment),
    );
    session_sets_with_plan(input, assignment, &plan)
}

/// Session sets with a precomputed under-MEV plan (search hot path
/// computes the plan once per leaf).
#[must_use]
pub fn session_sets_with_plan(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    plan: &UnderMevPlan,
) -> BTreeMap<String, f64> {
    let mut sets: BTreeMap<String, f64> = input
        .constraints
        .volume
        .groups
        .iter()
        .map(|group| (group.group.clone(), 0.0))
        .collect();
    for (position, chosen) in assignment.iter().enumerate() {
        if let Some(key) = &chosen.candidate.volume_target_key {
            if let Some(total) = sets.get_mut(key) {
                *total += f64::from(plan.effective_sets(assignment, position));
            }
        }
    }
    sets
}

/// Effective sets per position (template + under-MEV addition).
#[must_use]
pub fn effective_sets(assignment: &[Chosen<'_>], plan: &UnderMevPlan) -> Vec<u32> {
    (0..assignment.len())
        .map(|position| plan.effective_sets(assignment, position))
        .collect()
}

/// Post-session volume per constrained group: done plus this session.
#[must_use]
pub fn volume_after(input: &ResolverInput, assignment: &[Chosen<'_>]) -> BTreeMap<String, f64> {
    let plan = programme::under_mev_plan(
        input,
        assignment,
        base_time_estimate_minutes(input, assignment),
    );
    volume_after_with_plan(input, assignment, &plan)
}

/// Post-session volume with a precomputed under-MEV plan.
#[must_use]
pub fn volume_after_with_plan(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    plan: &UnderMevPlan,
) -> BTreeMap<String, f64> {
    let session = session_sets_with_plan(input, assignment, plan);
    input
        .constraints
        .volume
        .groups
        .iter()
        .map(|group| {
            (
                group.group.clone(),
                group.done_sets + session.get(&group.group).copied().unwrap_or(0.0),
            )
        })
        .collect()
}

/// Band factor: first band whose `max` the value reaches;
/// unknown value is neutral 1.0 (missing data never optimistic
/// or pessimistic beyond the supplied bands).
#[must_use]
pub fn band_factor(value: Option<f64>, bands: &[crate::input::BandFactor]) -> f64 {
    let Some(value) = value else { return 1.0 };
    for band in bands {
        if value <= band.max {
            return band.factor;
        }
    }
    bands.last().map_or(1.0, |band| band.factor)
}

/// Planned intensity for spinal scaling: supplied exposure
/// intensity when present, else the Epley ratio at final
/// (DUP-adjusted) `reps_low` / scheme `rir_low`, else unknown.
fn planned_intensity(chosen: &Chosen<'_>) -> Option<f64> {
    if let Some(intensity) = chosen.candidate.exposure.as_ref().and_then(|e| e.intensity) {
        return Some(intensity);
    }
    let rir = chosen.slot.scheme.rir_low?;
    let (reps_low, _) = programme::final_reps(chosen.slot, chosen.candidate);
    Some(epley_fraction(reps_low, rir))
}

/// Scaled spinal contribution of one distinct exercise in the
/// proposed session (PRG-SPINE-001, issue #105 item 2): base
/// cost x set-count band factor (sets aggregated across slots
/// choosing the exercise) x intensity band factor (highest
/// planned intensity among those slots — conservative, and
/// monotonic in both sets and intensity).
#[must_use]
pub fn spinal_contribution(
    input: &ResolverInput,
    base: f64,
    sets: u32,
    intensity: Option<f64>,
) -> f64 {
    let spinal = &input.constraints.spinal;
    base * band_factor(Some(f64::from(sets)), &spinal.set_factors)
        * band_factor(intensity, &spinal.intensity_factors)
}

/// Weekly spinal total after this session in scaled units:
/// already-spent plus each distinct chosen exercise's scaled
/// contribution. `Err(exercise_id)` when a chosen candidate's
/// base cost is unknown — unknown is never read as zero.
///
/// # Errors
/// The exercise id whose spinal cost is unknown.
pub fn spinal_total(input: &ResolverInput, assignment: &[Chosen<'_>]) -> Result<f64, String> {
    // exercise -> (base, aggregated sets, max intensity)
    let mut by_exercise: BTreeMap<&str, (f64, u32, Option<f64>)> = BTreeMap::new();
    for chosen in assignment {
        let exercise_id = chosen.candidate.exercise_id.as_str();
        let base = chosen
            .candidate
            .spinal_cost
            .ok_or_else(|| exercise_id.to_string())?;
        let entry = by_exercise.entry(exercise_id).or_insert((base, 0, None));
        entry.1 += chosen.slot.scheme.sets;
        if let Some(intensity) = planned_intensity(chosen) {
            entry.2 = Some(entry.2.map_or(intensity, |prev: f64| prev.max(intensity)));
        }
    }
    Ok(input.constraints.spinal.spent
        + by_exercise
            .values()
            .map(|(base, sets, intensity)| spinal_contribution(input, *base, *sets, *intensity))
            .sum::<f64>())
}

/// Maximum bipartite matching (Kuhn's algorithm): for each left item,
/// the right item it is matched to, if any. Used for required-pattern
/// coverage by distinct slots, here and in search pruning.
#[must_use]
pub fn max_matching(adjacency: &[Vec<usize>], right_count: usize) -> Vec<Option<usize>> {
    let mut matched_right: Vec<Option<usize>> = vec![None; right_count];
    for left in 0..adjacency.len() {
        let mut seen = vec![false; right_count];
        augment_matching(left, adjacency, &mut matched_right, &mut seen);
    }
    let mut matched_left: Vec<Option<usize>> = vec![None; adjacency.len()];
    for (right, left) in matched_right.iter().enumerate() {
        if let Some(left) = left {
            matched_left[*left] = Some(right);
        }
    }
    matched_left
}

/// Whether every left item can be matched to a distinct right item,
/// reusing caller-owned matching buffers. Search pruning calls this
/// for every visited node; it needs feasibility, not the mapping.
#[must_use]
pub fn max_matching_feasible(
    adjacency: &[Vec<usize>],
    right_count: usize,
    matched_right: &mut [Option<usize>],
    seen: &mut [bool],
) -> bool {
    matched_right[..right_count].fill(None);
    for left in 0..adjacency.len() {
        seen[..right_count].fill(false);
        if !augment_matching(left, adjacency, matched_right, seen) {
            return false;
        }
    }
    true
}

fn augment_matching(
    left: usize,
    adjacency: &[Vec<usize>],
    matched_right: &mut [Option<usize>],
    seen: &mut [bool],
) -> bool {
    for &right in &adjacency[left] {
        if seen[right] {
            continue;
        }
        seen[right] = true;
        match matched_right[right] {
            None => {
                matched_right[right] = Some(left);
                return true;
            }
            Some(other) => {
                if augment_matching(other, adjacency, matched_right, seen) {
                    matched_right[right] = Some(left);
                    return true;
                }
            }
        }
    }
    false
}

/// Whether a candidate covers a required-pattern key: required keys
/// are materialised volume-target keys, with the raw pattern accepted
/// as well so synthetic documents without keys still cover honestly.
#[must_use]
pub fn covers(candidate: &crate::input::Candidate, required: &str) -> bool {
    candidate.volume_target_key.as_deref() == Some(required)
        || candidate.pattern.as_deref() == Some(required)
}

/// Required patterns not coverable by distinct chosen slots.
#[must_use]
pub fn uncovered_required(input: &ResolverInput, assignment: &[Chosen<'_>]) -> Vec<String> {
    let required = &input.constraints.required_patterns;
    let adjacency: Vec<Vec<usize>> = required
        .iter()
        .map(|pattern| {
            assignment
                .iter()
                .enumerate()
                .filter(|(_, chosen)| covers(chosen.candidate, pattern))
                .map(|(index, _)| index)
                .collect()
        })
        .collect();
    let matched = max_matching(&adjacency, assignment.len());
    required
        .iter()
        .zip(matched)
        .filter(|(_, slot)| slot.is_none())
        .map(|(pattern, _)| pattern.clone())
        .collect()
}

/// Estimated session minutes: `sets * (set_seconds + rest)` over
/// emitted slots, plus the warm-up allowance. A planning estimate,
/// not a measured duration; rest defaults to 0 only when the scheme
/// carries none (power/quality work), never invented.
#[must_use]
pub fn time_estimate_minutes(input: &ResolverInput, assignment: &[Chosen<'_>]) -> f64 {
    let base = base_time_estimate_minutes(input, assignment);
    let plan = programme::under_mev_plan(input, assignment, base);
    time_estimate_with_plan(input, assignment, &plan)
}

/// Time estimate with a precomputed under-MEV plan: base estimate
/// plus each added set at its slot's set+rest cost, so the added
/// set is never free in the time-over comparison.
#[must_use]
pub fn time_estimate_with_plan(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    plan: &UnderMevPlan,
) -> f64 {
    if assignment.is_empty() {
        return 0.0;
    }
    let seconds: f64 = assignment
        .iter()
        .enumerate()
        .map(|(position, chosen)| {
            f64::from(plan.effective_sets(assignment, position))
                * (input.settings.time.set_seconds
                    + f64::from(chosen.slot.scheme.rest_seconds.unwrap_or(0)))
        })
        .sum();
    seconds / 60.0 + input.settings.time.warmup_estimate_minutes
}

/// Estimate without under-MEV additions: the base the obligation's
/// time-target block is judged against.
#[must_use]
pub fn base_time_estimate_minutes(input: &ResolverInput, assignment: &[Chosen<'_>]) -> f64 {
    if assignment.is_empty() {
        return 0.0;
    }
    let seconds: f64 = assignment
        .iter()
        .map(|chosen| {
            f64::from(chosen.slot.scheme.sets)
                * (input.settings.time.set_seconds
                    + f64::from(chosen.slot.scheme.rest_seconds.unwrap_or(0)))
        })
        .sum();
    seconds / 60.0 + input.settings.time.warmup_estimate_minutes
}

/// Active-region injury load, 0–1: the highest per-region weighted
/// demand over the session's working sets, counting only exercises
/// linked to that region. Soft penalty only — never feasibility, never
/// a filter. `None` when the preference is off, no region is active,
/// or no active region has usable weights; unknown demand reads the
/// supplied neutral (`unknown`) level value, never zero-risk and
/// never a compiled-in substitute — a document with the preference
/// active but no `unknown` value is invalid input (see `resolve`).
#[must_use]
pub fn injury_load(input: &ResolverInput, assignment: &[Chosen<'_>]) -> (Option<f64>, Vec<String>) {
    let plan = programme::under_mev_plan(
        input,
        assignment,
        base_time_estimate_minutes(input, assignment),
    );
    injury_load_inner(input, assignment, &plan, true)
}

/// Injury load with a precomputed under-MEV plan.
#[must_use]
pub fn injury_load_with_plan(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    plan: &UnderMevPlan,
) -> (Option<f64>, Vec<String>) {
    injury_load_inner(input, assignment, plan, true)
}

/// Injury load value only, without limitation strings: the search
/// hot path. Limitations are recomputed for the winner by
/// [`injury_load`].
#[must_use]
pub fn injury_load_value(input: &ResolverInput, assignment: &[Chosen<'_>]) -> Option<f64> {
    let plan = programme::under_mev_plan(
        input,
        assignment,
        base_time_estimate_minutes(input, assignment),
    );
    injury_load_inner(input, assignment, &plan, false).0
}

/// Injury load over the final prescribed working sets. Uses the same
/// per-region weighted-demand formula as selection, but takes the
/// post-reduction/post-session-fit set counts the athlete will
/// actually perform. The injury-preference top-set safety override
/// judges this load, so its active-region condition describes the
/// session actually prescribed. `None` when the preference is off, no
/// region is active, no sets remain, or the supplied neutral
/// `unknown` level value is absent.
#[must_use]
pub fn injury_load_for_sets(input: &ResolverInput, items: &[(&Candidate, f64)]) -> Option<f64> {
    injury_load_pairs(input, items, false).0
}

fn injury_load_inner(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    plan: &UnderMevPlan,
    collect_limitations: bool,
) -> (Option<f64>, Vec<String>) {
    let settings = &input.settings.injury_preference;
    if !settings.enabled || settings.active_regions.is_empty() {
        return (None, Vec::new());
    }
    let items: Vec<(&Candidate, f64)> = assignment
        .iter()
        .enumerate()
        .map(|(position, chosen)| {
            (
                chosen.candidate,
                f64::from(plan.effective_sets(assignment, position)),
            )
        })
        .collect();
    injury_load_pairs(input, &items, collect_limitations)
}

fn injury_load_pairs(
    input: &ResolverInput,
    items: &[(&Candidate, f64)],
    collect_limitations: bool,
) -> (Option<f64>, Vec<String>) {
    let settings = &input.settings.injury_preference;
    if !settings.enabled || settings.active_regions.is_empty() {
        return (None, Vec::new());
    }
    let total_sets: f64 = items.iter().map(|(_, sets)| *sets).sum();
    if total_sets <= 0.0 {
        return (None, Vec::new());
    }
    // A missing level value is an unknown fact, not zero risk: it
    // reads the supplied neutral (unknown) level value, never 0.0
    // optimistic and never a compiled-in 0.5. Validation rejects an
    // active preference without `unknown`; a direct caller that
    // bypasses it gets no signal plus a named limitation.
    let Some(neutral) = settings.level_values.get("unknown").copied() else {
        let limitations = if collect_limitations {
            vec!["injury_level_value_missing:unknown".to_string()]
        } else {
            Vec::new()
        };
        return (None, limitations);
    };
    let level_name = |level: DemandLevel| match level {
        DemandLevel::Unknown => "unknown",
        DemandLevel::Low => "low",
        DemandLevel::Moderate => "moderate",
        DemandLevel::High => "high",
    };
    let level_value = |level: DemandLevel| -> f64 {
        settings
            .level_values
            .get(level_name(level))
            .copied()
            .unwrap_or(neutral)
    };
    let mut limitations = Vec::new();
    if collect_limitations {
        for level in [DemandLevel::Low, DemandLevel::Moderate, DemandLevel::High] {
            if !settings.level_values.contains_key(level_name(level)) {
                limitations.push(format!("injury_level_value_missing:{}", level_name(level)));
            }
        }
    }
    let mut best: Option<f64> = None;
    for region in &settings.active_regions {
        let Some(weights) = settings.region_weights.get(region) else {
            if collect_limitations {
                limitations.push(format!("injury_region_weights_missing:{region}"));
            }
            continue;
        };
        let weight_total: f64 = weights.values().sum();
        if weight_total <= 0.0 {
            if collect_limitations {
                limitations.push(format!("injury_region_weights_missing:{region}"));
            }
            continue;
        }
        let mut weighted = 0.0;
        for (candidate, sets) in items {
            if !candidate.injury_regions.iter().any(|r| r == region) {
                continue;
            }
            let score: f64 = weights
                .iter()
                .map(|(dimension, weight)| {
                    let level = candidate
                        .demands
                        .get(dimension)
                        .copied()
                        .unwrap_or(DemandLevel::Unknown);
                    weight * level_value(level)
                })
                .sum();
            weighted += *sets * (score / weight_total);
        }
        let load = (weighted / total_sets).clamp(0.0, 1.0);
        best = Some(best.map_or(load, |current: f64| current.max(load)));
    }
    (best, limitations)
}

fn dedupe(limitations: Vec<String>) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    for limitation in limitations {
        if !out.contains(&limitation) {
            out.push(limitation);
        }
    }
    out
}

/// Role-class key vectors and breakdown entries, with limitations.
fn role_classes_and_entries(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    after: &BTreeMap<String, f64>,
    plan: &UnderMevPlan,
) -> (RoleClasses, Vec<RoleClassEntry>, Vec<String>) {
    let mut limitations = Vec::new();
    let mut role_classes = RoleClasses::empty(input);
    let mut role_entries: Vec<RoleClassEntry> = Vec::new();
    for (position, chosen) in assignment.iter().enumerate() {
        if chosen.slot.role == Role::Power {
            continue;
        }
        let effective = plan.effective_sets(assignment, position);
        let (criteria, class_limitations) =
            role_quality::classes_for(input, assignment, position, after, effective);
        limitations.extend(class_limitations);
        let values: Vec<i32> = criteria.iter().map(|entry| entry.class).collect();
        role_classes.extend(input, chosen.slot.role, values);
        role_entries.push(RoleClassEntry {
            slot_id: chosen.slot.id.clone(),
            role: chosen.slot.role,
            criteria,
        });
    }

    (role_classes, role_entries, limitations)
}

/// Assignment-specific warnings (counted at hierarchy step 5) and
/// volume-key limitations. Global warnings (all-at-cap, skipped
/// slots, budget) are constant across assignments and not counted.
fn assignment_warnings(assignment: &[Chosen<'_>]) -> (Vec<Warning>, Vec<String>) {
    let mut limitations = Vec::new();
    let mut warnings: Vec<Warning> = Vec::new();
    for chosen in assignment {
        if chosen.candidate.suitability.is_none() {
            warnings.push(Warning {
                code: "unrated_selected".to_string(),
                message: format!(
                    "{} selected for slot {} without a suitability rating",
                    chosen.candidate.exercise_id, chosen.slot.id
                ),
                slot_id: Some(chosen.slot.id.clone()),
            });
        }
        if chosen.candidate.load_fact.kind == LoadFactKind::Unknown
            && chosen.candidate.load_fact.unknown_reason == Some(LoadUnknownReason::NoE1rmBasis)
        {
            warnings.push(Warning {
                code: "unknown_load_basis".to_string(),
                message: format!(
                    "no e1RM basis for {} in slot {}; load stays unknown, never invented",
                    chosen.candidate.exercise_id, chosen.slot.id
                ),
                slot_id: Some(chosen.slot.id.clone()),
            });
        }
        if chosen.candidate.volume_target_key.is_none() && chosen.slot.role != Role::Power {
            limitations.push(format!("volume_target_key_missing:{}", chosen.slot.id));
        }
    }

    (warnings, limitations)
}

/// Hierarchy steps 1–2: band gate (with volume error) and top-set
/// intent gate, plus their limitations.
fn band_and_top_set(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    after: &BTreeMap<String, f64>,
    volume_total_after: f64,
    total_target: f64,
) -> (bool, Option<f64>, Option<bool>, TopSetGate, Vec<String>) {
    let mut limitations: Vec<String> = Vec::new();
    // 1. Band gate.
    let (band_inside, volume_error) = if input.constraints.volume.groups.is_empty()
        || total_target <= 0.0
    {
        limitations.push("volume_band_not_computable".to_string());
        (true, None)
    } else {
        let inside = volume_total_after >= input.constraints.volume.band_low_total_sets - EPSILON
            && volume_total_after <= input.constraints.volume.band_high_total_sets + EPSILON;
        let error: f64 = input
            .constraints
            .volume
            .groups
            .iter()
            .filter(|group| group.target_sets > 0.0)
            .map(|group| {
                (after.get(&group.group).copied().unwrap_or(0.0) - group.target_sets).abs()
            })
            .sum::<f64>()
            / total_target;
        (inside, Some(error))
    };

    // 2. Top-set intent, from the supplied fact on the main candidate.
    let intent = input.constraints.top_set.intent;
    let main = assignment
        .iter()
        .find(|chosen| chosen.slot.role == Role::Main);
    let (top_set_satisfied, top_set_gate) = match (intent, main) {
        (TopSetIntent::Off, _) => (None, TopSetGate::NeutralOrSatisfied),
        (_, None) => {
            limitations.push("top_set_no_main".to_string());
            (None, TopSetGate::NeutralOrSatisfied)
        }
        (_, Some(main)) => match main.candidate.top_set_would_apply {
            None => {
                limitations.push(format!("top_set_fact_unknown:{}", main.slot.id));
                (None, TopSetGate::NeutralOrSatisfied)
            }
            Some(applies) => {
                let gate = if intent == TopSetIntent::Required && !applies {
                    TopSetGate::RequiredUnsatisfied
                } else {
                    TopSetGate::NeutralOrSatisfied
                };
                (Some(applies), gate)
            }
        },
    };

    (
        band_inside,
        volume_error,
        top_set_satisfied,
        top_set_gate,
        limitations,
    )
}

/// Hard feasibility: spinal cap and required-pattern coverage.
/// Returns the weekly spinal total when feasible.
fn hard_feasibility(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
) -> Result<f64, Infeasibility> {
    // Hard feasibility before any soft comparison.
    let spinal_total = match spinal_total(input, assignment) {
        Ok(total) => total,
        Err(exercise_id) => {
            return Err(Infeasibility {
                constraint: InfeasibleConstraint::SpinalCap,
                slot_id: assignment
                    .iter()
                    .find(|chosen| chosen.candidate.exercise_id == exercise_id)
                    .map(|chosen| chosen.slot.id.clone()),
                detail: format!(
                    "spinal cost of {exercise_id} is unknown; cap feasibility cannot be proved"
                ),
            });
        }
    };
    if spinal_total > input.constraints.spinal.cap + EPSILON {
        return Err(Infeasibility {
            constraint: InfeasibleConstraint::SpinalCap,
            slot_id: None,
            detail: format!(
                "weekly spinal total {spinal_total:.3} exceeds cap {:.3} (scaled units)",
                input.constraints.spinal.cap
            ),
        });
    }
    let uncovered = uncovered_required(input, assignment);
    if !uncovered.is_empty() {
        return Err(Infeasibility {
            constraint: InfeasibleConstraint::RequiredPatternUncovered,
            slot_id: None,
            detail: format!(
                "required patterns not covered by distinct slots: {}",
                uncovered.join(", ")
            ),
        });
    }

    Ok(spinal_total)
}

/// Role-class vectors only, for [`key_core`].
fn role_classes_core(
    prepared: &Prepared,
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    after: &[f64],
    plan: &UnderMevPlan,
) -> RoleClasses {
    let mut role_classes = RoleClasses::empty_for_order(prepared.role_order());
    for (position, chosen) in assignment.iter().enumerate() {
        if chosen.slot.role == Role::Power {
            continue;
        }
        let role = chosen.slot.role;
        let index = prepared.role_index(role);
        let effective = plan.effective_sets(assignment, position);
        role_quality::class_values_for(
            input,
            assignment,
            position,
            after,
            prepared.criteria(role),
            effective,
            |value| role_classes.push_at(index, value),
        );
    }
    role_classes
}

/// Fast key-only evaluation for search leaves: hard feasibility
/// (spinal cap; required-pattern coverage unless
/// `assume_required_covered`, which search sets because its pruning
/// already proved coverage matchable at the leaf) and the
/// lexicographic core, with no breakdown, warning or limitation
/// strings allocated. `None` is hard infeasibility. The winner is
/// re-evaluated in full by [`evaluate`], which derives its key from
/// this same core, so search ordering and reported breakdown cannot
/// disagree.
fn seeded_tie(seed: u64, assignment: &[Chosen<'_>]) -> u64 {
    dwell::assignment_tie_key_iter(
        seed,
        assignment.iter().map(|chosen| {
            (
                chosen.slot.id.as_str(),
                chosen.candidate.exercise_id.as_str(),
            )
        }),
    )
}

#[must_use]
pub fn key_core(
    prepared: &Prepared,
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    assume_required_covered: bool,
) -> Option<KeyCore> {
    key_core_impl(prepared, input, assignment, assume_required_covered, true)
}

/// Search-leaf key evaluation after the search has already proved
/// spinal and required-pattern feasibility. Skips the duplicate hard
/// checks; all ranking fields are identical to [`key_core`].
#[must_use]
pub(crate) fn key_core_unchecked(
    prepared: &Prepared,
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
) -> Option<KeyCore> {
    #[cfg(debug_assertions)]
    match spinal_total(input, assignment) {
        Ok(spinal) => debug_assert!(spinal <= input.constraints.spinal.cap + EPSILON),
        Err(exercise) => panic!("search leaf has unknown spinal cost: {exercise}"),
    }
    key_core_impl(prepared, input, assignment, true, false)
}

#[allow(clippy::too_many_lines)] // the leaf hierarchy is deliberately one linear key computation
fn key_core_impl(
    prepared: &Prepared,
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    assume_required_covered: bool,
    check_spinal: bool,
) -> Option<KeyCore> {
    // Hard feasibility: scaled spinal cap, unknown never zero.
    if check_spinal {
        let Ok(spinal) = spinal_total(input, assignment) else {
            return None;
        };
        if spinal > input.constraints.spinal.cap + EPSILON {
            return None;
        }
    }
    if !assume_required_covered && !uncovered_required(input, assignment).is_empty() {
        return None;
    }

    // Under-MEV obligation (issue #96): planned once per leaf; its
    // sets count in volume, role classes, time and injury load.
    let plan = if input.under_mev.enabled
        && input
            .under_mev
            .groups
            .iter()
            .any(|group| group.status == crate::input::LandmarkStatus::Under)
    {
        programme::under_mev_plan(
            input,
            assignment,
            base_time_estimate_minutes(input, assignment),
        )
    } else {
        programme::UnderMevPlan::no_additions()
    };
    // Post-session volume per constrained group, aligned with
    // `constraints.volume.groups`.
    let groups = &input.constraints.volume.groups;
    let mut after: Vec<f64> = groups.iter().map(|group| group.done_sets).collect();
    for (position, chosen) in assignment.iter().enumerate() {
        if let Some(key) = &chosen.candidate.volume_target_key {
            if let Some(index) = groups.iter().position(|group| &group.group == key) {
                after[index] += f64::from(plan.effective_sets(assignment, position));
            }
        }
    }
    let total_target: f64 = groups.iter().map(|group| group.target_sets).sum();
    let volume_total_after: f64 = after.iter().sum();

    // 1. Band gate, with symmetric volume error.
    let (band, volume_error) = if groups.is_empty() || total_target <= 0.0 {
        (BandGate::Inside, None)
    } else {
        let inside = volume_total_after >= input.constraints.volume.band_low_total_sets - EPSILON
            && volume_total_after <= input.constraints.volume.band_high_total_sets + EPSILON;
        let error: f64 = groups
            .iter()
            .zip(&after)
            .filter(|(group, _)| group.target_sets > 0.0)
            .map(|(group, after)| (after - group.target_sets).abs())
            .sum::<f64>()
            / total_target;
        (
            if inside {
                BandGate::Inside
            } else {
                BandGate::Outside
            },
            Some(error),
        )
    };

    // 2. Top-set intent, from the supplied fact on the main candidate.
    let intent = input.constraints.top_set.intent;
    let top_set = match assignment
        .iter()
        .find(|chosen| chosen.slot.role == Role::Main)
    {
        Some(main)
            if intent == TopSetIntent::Required
                && main.candidate.top_set_would_apply == Some(false) =>
        {
            TopSetGate::RequiredUnsatisfied
        }
        _ => TopSetGate::NeutralOrSatisfied,
    };

    // 3. Role classes, main then secondary then accessory.
    let role_classes = role_classes_core(prepared, input, assignment, &after, &plan);

    // 4-6. Volume closeness (above), recovery/practicality, rank.
    let estimate = time_estimate_with_plan(input, assignment, &plan);
    let time_over = input
        .constraints
        .time_target_minutes
        .map_or(0.0, |target| (estimate - f64::from(target)).max(0.0));
    #[allow(clippy::cast_possible_truncation)]
    let warning_count = assignment
        .iter()
        .map(|chosen| {
            u32::from(chosen.candidate.suitability.is_none())
                + u32::from(
                    chosen.candidate.load_fact.kind == LoadFactKind::Unknown
                        && chosen.candidate.load_fact.unknown_reason
                            == Some(LoadUnknownReason::NoE1rmBasis),
                )
        })
        .sum();
    let rank_cost: u64 = assignment.iter().map(|chosen| u64::from(chosen.rank)).sum();
    let seeded_tie = seeded_tie(prepared.seed, assignment);
    let injury_load_micro = injury_load_inner(input, assignment, &plan, false)
        .0
        .map(micro);

    Some(KeyCore {
        band,
        top_set,
        role_classes,
        volume_error_micro: Reverse(volume_error.map(micro)),
        time_over_micro: Reverse(micro(time_over)),
        injury_load_micro: Reverse(injury_load_micro),
        warning_count: Reverse(warning_count),
        rank_cost: Reverse(rank_cost),
        seeded_tie: Reverse(seeded_tie),
    })
}

/// Evaluate one complete assignment (template order). Hard
/// infeasibility is a typed [`Infeasibility`]; feasible assignments
/// return their quality key and breakdown.
///
/// # Errors
/// [`InfeasibleConstraint::SpinalCap`] when the scaled total
/// exceeds the cap or a chosen cost is unknown;
/// [`InfeasibleConstraint::RequiredPatternUncovered`] when required
/// patterns cannot be covered by distinct slots.
pub fn evaluate(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    seed: u64,
) -> Result<Evaluation, Infeasibility> {
    let spinal_total = hard_feasibility(input, assignment)?;

    let mut limitations: Vec<String> = Vec::new();
    let plan = programme::under_mev_plan(
        input,
        assignment,
        base_time_estimate_minutes(input, assignment),
    );
    let session = session_sets_with_plan(input, assignment, &plan);
    let after = volume_after_with_plan(input, assignment, &plan);
    let volume_total_after: f64 = after.values().sum();
    let total_target: f64 = input
        .constraints
        .volume
        .groups
        .iter()
        .map(|group| group.target_sets)
        .sum();

    let (band_inside, volume_error, top_set_satisfied, top_set_gate, band_limitations) =
        band_and_top_set(input, assignment, &after, volume_total_after, total_target);
    limitations.extend(band_limitations);

    // 3. Role classes.
    let (role_classes, role_entries, role_limitations) =
        role_classes_and_entries(input, assignment, &after, &plan);
    limitations.extend(role_limitations);

    let (warnings, warning_limitations) = assignment_warnings(assignment);
    limitations.extend(warning_limitations);

    // 5. Recovery/practicality.
    let estimate = time_estimate_with_plan(input, assignment, &plan);
    let time_over = if let Some(target) = input.constraints.time_target_minutes {
        (estimate - f64::from(target)).max(0.0)
    } else {
        limitations.push("time_target_missing".to_string());
        0.0
    };
    let (injury, injury_limitations) = injury_load_with_plan(input, assignment, &plan);
    limitations.extend(injury_limitations);

    // 6. Rank cost, seeded tie key (in the core), then canonical order.
    let rank_cost: u64 = assignment.iter().map(|chosen| u64::from(chosen.rank)).sum();
    let mut stable_order: Vec<String> = assignment
        .iter()
        .map(|chosen| format!("{}={}", chosen.slot.id, chosen.candidate.exercise_id))
        .collect();
    stable_order.sort();
    let limitations = dedupe(limitations);
    #[allow(clippy::cast_possible_truncation)]
    let warning_count = warnings.len() as u32;

    // The reported key comes from the same core search compared, so
    // the two paths cannot disagree; the breakdown fields above are
    // its unquantised reading. `role_classes`/`top_set_gate` from the
    // breakdown path must match the core (asserted in debug builds).
    let Some(core) = key_core(&Prepared::new(input, seed), input, assignment, true) else {
        // Unreachable: hard feasibility was proved above and the core
        // checks nothing else. Surfaced typed, never a panic.
        return Err(Infeasibility {
            constraint: InfeasibleConstraint::SpinalCap,
            slot_id: None,
            detail: "internal divergence between feasibility check and key core".to_string(),
        });
    };
    debug_assert_eq!(core.role_classes, role_classes);
    debug_assert_eq!(core.top_set, top_set_gate);
    debug_assert_eq!(
        core.band,
        if band_inside {
            BandGate::Inside
        } else {
            BandGate::Outside
        }
    );
    let key = core.into_quality_key(stable_order.clone());
    let breakdown = QualityKeyBreakdown {
        band_inside,
        top_set_intent_satisfied: top_set_satisfied,
        role_classes: role_entries,
        volume_error,
        time_over_target_minutes: time_over,
        injury_load: injury,
        warning_count,
        rank_cost,
        spinal_total,
        volume_total_after_sets: volume_total_after,
        time_estimate_minutes: estimate,
        stable_order,
        limitations,
    };
    Ok(Evaluation {
        key,
        breakdown,
        volume_after: after,
        session_sets: session,
        under_mev_added: plan.added.clone(),
        under_mev: plan.outcome.clone(),
        warnings,
    })
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::TopSetIntent;
    use crate::test_support::{candidate, input, slot};

    fn assignment<'a>(
        slots: &'a [crate::input::SlotInput],
        candidates: &'a [crate::input::Candidate],
    ) -> Vec<Chosen<'a>> {
        slots
            .iter()
            .zip(candidates)
            .map(|(slot, candidate)| Chosen {
                slot,
                candidate,
                rank: 0,
            })
            .collect()
    }

    #[test]
    fn spinal_cap_and_unknown_cost_are_hard() {
        let mut doc = input();
        doc.constraints.spinal.spent = 5.5;
        let slots = vec![slot("main", Role::Main, true, vec![])];
        let mut heavy = candidate("heavy", "squat");
        heavy.spinal_cost = Some(1.0);
        let err = evaluate(&doc, &assignment(&slots, &[heavy]), 42).unwrap_err();
        assert_eq!(err.constraint, InfeasibleConstraint::SpinalCap);

        let mut unknown = candidate("unknown", "squat");
        unknown.spinal_cost = None;
        let err = evaluate(&doc, &assignment(&slots, &[unknown]), 42).unwrap_err();
        assert_eq!(err.constraint, InfeasibleConstraint::SpinalCap);
        assert!(err.detail.contains("unknown"));
    }

    #[test]
    fn spinal_total_scales_with_sets_and_intensity() {
        // Issue #105 item 2: five heavy sets cost more than one
        // light set in the established scaled unit.
        let mut doc = input();
        doc.constraints.spinal.set_factors = vec![
            crate::input::BandFactor {
                max: 3.0,
                factor: 0.85,
            },
            crate::input::BandFactor {
                max: 5.0,
                factor: 1.0,
            },
            crate::input::BandFactor {
                max: 1000.0,
                factor: 1.15,
            },
        ];
        doc.constraints.spinal.intensity_factors = vec![
            crate::input::BandFactor {
                max: 0.75,
                factor: 0.85,
            },
            crate::input::BandFactor {
                max: 0.85,
                factor: 1.0,
            },
            crate::input::BandFactor {
                max: 10.0,
                factor: 1.15,
            },
        ];
        let total = |sets: u32, intensity: f64| {
            let mut slot = slot("main", Role::Main, true, vec![]);
            slot.scheme.sets = sets;
            let mut cand = candidate("heavy", "hinge");
            cand.spinal_cost = Some(2.0);
            cand.exposure = Some(crate::input::ExposureInputs {
                intensity: Some(intensity),
                e1rm_quality: None,
                e1rm_age_days: None,
            });
            spinal_total(&doc, &assignment(&[slot], &[cand])).unwrap()
        };
        assert!((total(1, 0.70) - 2.0 * 0.85 * 0.85).abs() < 1e-9);
        assert!(total(5, 0.70) > total(1, 0.70));
        assert!(total(6, 0.70) > total(5, 0.70));
        assert!(total(5, 0.90) > total(5, 0.80));
        assert!(total(5, 0.80) > total(5, 0.70));
    }

    #[test]
    fn required_patterns_need_distinct_slots() {
        let mut doc = input();
        doc.constraints.required_patterns = vec!["squat".into(), "squat".into()];
        let slots = vec![slot("main", Role::Main, true, vec![])];
        let err = evaluate(&doc, &assignment(&slots, &[candidate("a", "squat")]), 42).unwrap_err();
        assert_eq!(
            err.constraint,
            InfeasibleConstraint::RequiredPatternUncovered
        );
    }

    #[test]
    fn band_gate_outranks_role_classes_and_rank() {
        // Two assignments identical except session sets move the total
        // in/out of band: inside wins even with worse rank cost.
        let doc = input();
        let mut inside_slot = slot("main", Role::Main, true, vec![]);
        inside_slot.scheme.sets = 3; // done 3 + 3 = 6, band 5..7
        let mut outside_slot = inside_slot.clone();
        outside_slot.scheme.sets = 9; // total 12, outside
        let cand = candidate("a", "squat");
        let inside = evaluate(
            &doc,
            &[Chosen {
                slot: &inside_slot,
                candidate: &cand,
                rank: 9,
            }],
            42,
        )
        .unwrap();
        let outside = evaluate(
            &doc,
            &[Chosen {
                slot: &outside_slot,
                candidate: &cand,
                rank: 0,
            }],
            42,
        )
        .unwrap();
        assert!(inside.breakdown.band_inside);
        assert!(!outside.breakdown.band_inside);
        assert!(inside.key > outside.key);
    }

    #[test]
    fn required_top_set_unsatisfied_ranks_below_neutral() {
        let mut doc = input();
        doc.constraints.top_set.intent = TopSetIntent::Required;
        let slots = vec![slot("main", Role::Main, true, vec![])];
        let mut applies = candidate("a", "squat");
        applies.top_set_would_apply = Some(true);
        let mut blocked = candidate("a", "squat");
        blocked.top_set_would_apply = Some(false);
        let mut unknown = candidate("a", "squat");
        unknown.top_set_would_apply = None;
        let yes = evaluate(&doc, &assignment(&slots, &[applies]), 42).unwrap();
        let no = evaluate(&doc, &assignment(&slots, &[blocked]), 42).unwrap();
        let unknown_eval = evaluate(&doc, &assignment(&slots, &[unknown]), 42).unwrap();
        assert!(yes.key > no.key);
        assert!(
            unknown_eval.key > no.key,
            "unknown is neutral, not a violation"
        );
        assert_eq!(unknown_eval.breakdown.top_set_intent_satisfied, None);
        assert!(unknown_eval
            .breakdown
            .limitations
            .iter()
            .any(|l| l.starts_with("top_set_fact_unknown")));
    }

    #[test]
    fn injury_load_counts_only_linked_exercises() {
        let mut doc = input();
        doc.settings.injury_preference.enabled = true;
        doc.settings.injury_preference.active_regions = vec!["low_back".into()];
        doc.settings.injury_preference.level_values =
            BTreeMap::from([("high".to_string(), 1.0), ("unknown".to_string(), 0.5)]);
        doc.settings.injury_preference.region_weights = BTreeMap::from([(
            "low_back".to_string(),
            BTreeMap::from([("axial_spinal".to_string(), 1.0)]),
        )]);
        let slots = vec![slot("main", Role::Main, true, vec![])];
        let mut linked = candidate("a", "squat");
        linked.injury_regions = vec!["low_back".into()];
        linked.demands = BTreeMap::from([("axial_spinal".to_string(), DemandLevel::High)]);
        let unlinked = candidate("a", "squat");
        let linked_eval = evaluate(&doc, &assignment(&slots, &[linked]), 42).unwrap();
        let unlinked_eval = evaluate(&doc, &assignment(&slots, &[unlinked]), 42).unwrap();
        assert_eq!(linked_eval.breakdown.injury_load, Some(1.0));
        assert_eq!(unlinked_eval.breakdown.injury_load, Some(0.0));
        assert!(unlinked_eval.key > linked_eval.key);
    }

    #[test]
    fn injury_load_missing_level_value_is_neutral_not_zero() {
        // level_values carries only high/unknown; a moderate demand
        // must read the supplied neutral unknown value (0.25 here, so
        // a compiled-in 0.5 would fail), not 0.0.
        let mut doc = input();
        doc.settings.injury_preference.enabled = true;
        doc.settings.injury_preference.active_regions = vec!["low_back".into()];
        doc.settings.injury_preference.level_values =
            BTreeMap::from([("high".to_string(), 1.0), ("unknown".to_string(), 0.25)]);
        doc.settings.injury_preference.region_weights = BTreeMap::from([(
            "low_back".to_string(),
            BTreeMap::from([("axial_spinal".to_string(), 1.0)]),
        )]);
        let slots = vec![slot("main", Role::Main, true, vec![])];
        let mut linked = candidate("a", "squat");
        linked.injury_regions = vec!["low_back".into()];
        linked.demands = BTreeMap::from([("axial_spinal".to_string(), DemandLevel::Moderate)]);
        let eval = evaluate(&doc, &assignment(&slots, &[linked]), 42).unwrap();
        assert_eq!(eval.breakdown.injury_load, Some(0.25));
        assert!(eval
            .breakdown
            .limitations
            .iter()
            .any(|l| l == "injury_level_value_missing:moderate"));
    }

    #[test]
    fn injury_load_without_supplied_unknown_is_no_signal() {
        // No compiled neutral: without a supplied `unknown` value the
        // load is unknown (None) with a named limitation.
        let mut doc = input();
        doc.settings.injury_preference.enabled = true;
        doc.settings.injury_preference.active_regions = vec!["low_back".into()];
        doc.settings.injury_preference.level_values = BTreeMap::from([("high".to_string(), 1.0)]);
        doc.settings.injury_preference.region_weights = BTreeMap::from([(
            "low_back".to_string(),
            BTreeMap::from([("axial_spinal".to_string(), 1.0)]),
        )]);
        let slots = vec![slot("main", Role::Main, true, vec![])];
        let linked = candidate("a", "squat");
        let (load, limitations) = injury_load(&doc, &assignment(&slots, &[linked]));
        assert_eq!(load, None);
        assert!(limitations
            .iter()
            .any(|l| l == "injury_level_value_missing:unknown"));
    }

    #[test]
    fn feasible_matching_agrees_with_the_mapping_result() {
        let mut matched = vec![None; 2];
        let mut seen = vec![false; 2];
        let matchable = vec![vec![0, 1], vec![0]];
        assert!(max_matching(&matchable, 2).iter().all(Option::is_some));
        assert!(max_matching_feasible(
            &matchable,
            2,
            &mut matched,
            &mut seen
        ));

        let not_matchable = vec![vec![0], vec![0]];
        assert!(max_matching(&not_matchable, 2).iter().any(Option::is_none));
        assert!(!max_matching_feasible(
            &not_matchable,
            2,
            &mut matched,
            &mut seen
        ));
    }
}

//! The iOS load catalogue: an exact precomputed substitution
//! table (schema v26, issue #137, owner option B).
//!
//! The phone must substitute an exercise offline with exactly
//! the load the online forced-substitution path would solve.
//! The earlier scalar contract (`load-catalogue/v1`: one base
//! load plus a phone-side Epley tail) cannot express that
//! decision — accessory forced loads are e1RM-solved at varying
//! reps/RIR, latest-load reuse is constant across reps, and
//! the continuity/flare RIR adds and floors, the back-flare
//! hold re-solve ratio, the erector dose and bodyweight set
//! loss have no scalar form — so the core ships the decision
//! itself: for every taxonomy exercise, the solved load and
//! effective RIR for essential and accessory shapes over the
//! reps/RIR grid, plus the set cap/delta, the erector dose,
//! availability with its typed reason, and VBT targets by rep
//! count. The phone is lookup only; it applies no modifier
//! arithmetic for this contract.
//!
//! Derivation is a dedicated pass, not synthetic sessions
//! through selection/search: each exercise's candidate facts
//! are derived with the same primitives the forced path uses
//! (history basis/decay and load-fact derivation, safety
//! derivation, eligibility, flare/continuity modifiers,
//! `programme::reduce_slot`, `loads::solve`), in the forced
//! shape — DUP, under-MEV, deload, per-lift/injury-ceiling
//! reduction, trims, technique/minimum/time-fit and top-set
//! structure never apply to a forced pick, so they never
//! apply here either; back-flare hold/dose, continuity and
//! the load-stack floor do, exactly as online. The acceptance
//! oracle is Rust-to-Rust consistency with that forced path.
//!
//! Raw facts are reused, not duplicated: working-set history
//! is `history.continuity_sets` (every working set, the same
//! rows the basis/evidence derivations filter by equivalents
//! and window) and VBT targets come from the calibration the
//! plan already derived. The request adds only what the plan
//! document bounds to its pools: all-taxonomy static candidate
//! facts, all-exercise equivalents/e1RM-applicability,
//! override/withdrawal rows and suitability/constraint rows.
//!
//! Best effort (owner decision): the request subdocument is
//! decoded independently of the plan document, and any
//! catalogue failure returns a typed error beside a resolved
//! plan — never a failed plan, and never an invented load:
//! missing data is a null cell with its typed reason.

use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};

use crate::dates::Date;
use crate::input::{
    Candidate, ConstraintRow, E1rmOverrideRow, E1rmWithdrawalRow, LoadSource, ResolverInput, Role,
    Scheme, SlotInput, SuitabilityRow,
};
use crate::rir::WorkingRir;
use crate::vbt::VbtTargetOut;

/// Client-facing catalogue contract version. Mechanism, not
/// policy: it names the wire shape the phone decodes.
pub const CATALOGUE_VERSION: &str = "load-catalogue/v2";

/// Grid bounds of the exact table: reps 1..=20 at working RIR
/// 0..=5 (owner option B). A substitution shape outside the
/// grid has no catalogue cell and must not be extrapolated;
/// the client reports it outside the grid instead.
pub const GRID_REPS_MIN: u32 = 1;
pub const GRID_REPS_MAX: u32 = 20;
pub const GRID_RIR_MIN: u32 = 0;
pub const GRID_RIR_MAX: u32 = 5;

/// The catalogue request subdocument (schema v26): only the
/// all-taxonomy facts the plan document bounds to its pools.
/// Decoded independently so a malformed request cannot fail
/// the plan (best effort).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CatalogueRequest {
    /// Static candidate facts for every taxonomy exercise, in
    /// catalogue order — the same fact shape a pool candidate
    /// carries, with no derived fact on the wire.
    pub exercises: Vec<Candidate>,
    /// History equivalents per exercise (taxonomy order).
    pub equivalents: BTreeMap<String, Vec<String>>,
    /// Whether an e1RM is meaningful per exercise appearing in
    /// the history rows (absent = not applicable, fail closed).
    pub e1rm_applicable: BTreeMap<String, bool>,
    /// Measured e1RM override rows for every exercise
    /// effective on or before the session date.
    pub overrides: Vec<E1rmOverrideRow>,
    /// Override withdrawal rows, same bound.
    pub withdrawals: Vec<E1rmWithdrawalRow>,
    /// Latest suitability rating per exercise on or before the
    /// session date.
    pub suitability_rows: Vec<SuitabilityRow>,
    /// Constraint records that can match any taxonomy exercise
    /// by exercise or pattern, with supersession closure.
    pub constraint_rows: Vec<ConstraintRow>,
    /// Quality-stop wording for power work (pattern-registry
    /// YAML, supplied; the core compiles in no wording).
    pub quality_stop: Option<String>,
}

/// Typed catalogue failure beside a resolved plan (best
/// effort): the catalogue is omitted, the plan stands.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CatalogueErrorOut {
    /// Machine-readable code: `catalogue_request_invalid` or
    /// `catalogue_derivation_failed`.
    pub code: String,
    /// Human-readable detail for diagnostics; never parsed.
    pub message: String,
}

impl CatalogueErrorOut {
    fn invalid(message: String) -> Self {
        Self {
            code: "catalogue_request_invalid".to_string(),
            message,
        }
    }

    fn failed(message: String) -> Self {
        Self {
            code: "catalogue_derivation_failed".to_string(),
            message,
        }
    }
}

/// One shape's exact cells over the grid, row-major by reps
/// then RIR. A scalar broadcasts to every cell: the encoding
/// states a constant decision once instead of 120 times, and
/// lookup is identical either way.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum CellValues<T> {
    /// Every cell, row-major (reps outer, RIR inner).
    Table(Vec<Option<T>>),
    /// One value for every cell (`None` = no load/RIR target).
    Scalar(Option<T>),
}

impl<T: Copy + PartialEq> CellValues<T> {
    fn from_cells(cells: Vec<Option<T>>) -> Self {
        if let Some(first) = cells.first() {
            if cells.iter().all(|cell| cell == first) {
                return Self::Scalar(*first);
            }
        }
        Self::Table(cells)
    }

    /// The cell at `reps`/`rir`, or `None` outside the grid.
    #[must_use]
    pub fn get(&self, reps: u32, rir: u32) -> Option<Option<T>> {
        if !(GRID_REPS_MIN..=GRID_REPS_MAX).contains(&reps)
            || !(GRID_RIR_MIN..=GRID_RIR_MAX).contains(&rir)
        {
            return None;
        }
        match self {
            Self::Scalar(value) => Some(*value),
            Self::Table(cells) => {
                let rir_span = usize::try_from(GRID_RIR_MAX - GRID_RIR_MIN + 1).unwrap_or(0);
                let index = usize::try_from(reps - GRID_REPS_MIN).unwrap_or(0) * rir_span
                    + usize::try_from(rir - GRID_RIR_MIN).unwrap_or(0);
                cells.get(index).copied()
            }
        }
    }
}

/// Exact cells for one substitution shape (essential or
/// accessory): the solved load and the effective RIR the
/// forced path would prescribe at each grid point.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CatalogueShapeOut {
    pub load_kg: CellValues<f64>,
    pub effective_rir: CellValues<u32>,
}

/// One VBT target at one rep count, in the shape the client
/// already decodes (`vbt_target`).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CatalogueVbtTarget {
    pub target_mps: f64,
    pub low_mps: Option<f64>,
    pub high_mps: Option<f64>,
    pub rep_count: u32,
    pub rir_low: u32,
    pub rir_high: u32,
    pub scope: String,
    pub n_sets: u32,
    pub n_sessions: u32,
}

/// One exercise's catalogue entry. An unavailable exercise
/// carries its typed refusal reason and no table: the phone
/// must not offer it a load. `accessory` is `None` when the
/// accessory cells are identical to the essential cells (the
/// common case; the shapes differ only where role/essentiality
/// moves a flare response) or when the exercise is
/// unavailable — `available` tells the two apart.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
// Wire shape: the bools are independent stated facts of the
// client contract (availability, bodyweight, power, time-based),
// not a state machine.
#[allow(clippy::struct_excessive_bools)]
pub struct CatalogueEntryOut {
    pub available: bool,
    pub unavailable_reason: Option<String>,
    pub unavailable_detail: Option<String>,
    pub bodyweight: bool,
    pub power: bool,
    pub time_based: bool,
    /// Rounding increment the loads were solved to, kg.
    pub increment_kg: f64,
    /// Typed load-fact kind the cells were solved from.
    pub load_source: String,
    /// Why cells carry no load, when they do not.
    pub load_unknown_reason: Option<String>,
    /// Set ceiling from a live erector dose, if one applies.
    pub sets_cap: Option<u32>,
    /// Set delta applied before the cap (bodyweight continuity
    /// set loss is -1, floor one set; otherwise 0).
    pub sets_delta: i32,
    /// Erector dose load ceiling when a dose applies; the
    /// table cells already carry it as their load.
    pub dose_load_kg: Option<f64>,
    pub dose_sets_cap: Option<u32>,
    pub essential: Option<CatalogueShapeOut>,
    pub accessory: Option<CatalogueShapeOut>,
    /// VBT target by rep count (sparse; absent = no target).
    pub vbt_targets: BTreeMap<String, CatalogueVbtTarget>,
}

/// The grid the table covers, stated in the document so the
/// client never guesses its bounds.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CatalogueGrid {
    pub reps_min: u32,
    pub reps_max: u32,
    pub rir_min: u32,
    pub rir_max: u32,
}

/// The exact load catalogue shipped with an issued plan.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct LoadCatalogueOut {
    pub catalogue_version: String,
    pub as_of: String,
    pub grid: CatalogueGrid,
    pub exercises: BTreeMap<String, CatalogueEntryOut>,
}

fn validate_request(request: &CatalogueRequest) -> Result<(), CatalogueErrorOut> {
    if request.exercises.is_empty() {
        return Err(CatalogueErrorOut::invalid(
            "catalogue request carries no exercises".to_string(),
        ));
    }
    let mut seen: BTreeSet<&str> = BTreeSet::new();
    for candidate in &request.exercises {
        if candidate.exercise_id.is_empty() || !seen.insert(candidate.exercise_id.as_str()) {
            return Err(CatalogueErrorOut::invalid(format!(
                "catalogue request has an empty or duplicate exercise id {:?}",
                candidate.exercise_id
            )));
        }
        if !candidate.rounding_increment_kg.is_finite() || candidate.rounding_increment_kg <= 0.0 {
            return Err(CatalogueErrorOut::invalid(format!(
                "catalogue exercise {:?} rounding_increment_kg must be finite and positive",
                candidate.exercise_id
            )));
        }
        if let Some(inc) = candidate.load_increment_kg {
            if !inc.is_finite() || inc <= 0.0 {
                return Err(CatalogueErrorOut::invalid(format!(
                    "catalogue exercise {:?} load_increment_kg must be finite and positive",
                    candidate.exercise_id
                )));
            }
        }
        if let Some(cost) = candidate.spinal_cost {
            if !cost.is_finite() || cost < 0.0 {
                return Err(CatalogueErrorOut::invalid(format!(
                    "catalogue exercise {:?} spinal_cost must be finite and non-negative",
                    candidate.exercise_id
                )));
            }
        }
    }
    for row in &request.overrides {
        if !row.e1rm_kg.is_finite() || row.e1rm_kg <= 0.0 {
            return Err(CatalogueErrorOut::invalid(format!(
                "catalogue override {} e1rm_kg must be finite and positive",
                row.override_id
            )));
        }
    }
    Ok(())
}

/// The forced-substitution slot shape for one exercise at one
/// grid point: role main for an essential shape and accessory
/// otherwise, the load source the forced path stamps
/// (bodyweight stays bodyweight, any other loadable exercise
/// is e1RM-solved essential or not, a non-loadable
/// non-bodyweight exercise keeps double progression), power
/// patterns carry no RIR, and top-set structure never applies.
/// Set count is a shape carrier only: the set outcome is read
/// from the reduction flags (dose cap, bodyweight set loss),
/// never from a probed count.
fn forced_slot(
    candidate: &Candidate,
    essential: bool,
    power: bool,
    reps: u32,
    rir: WorkingRir,
    quality_stop: Option<&str>,
) -> SlotInput {
    let load_source = if candidate.bodyweight {
        LoadSource::Bodyweight
    } else if candidate.loadable {
        LoadSource::E1rm
    } else {
        LoadSource::DoubleProgression
    };
    SlotInput {
        group_shape: Vec::new(),
        id: format!(
            "catalogue-{}-{}",
            if essential { "essential" } else { "accessory" },
            candidate.exercise_id
        ),
        role: if essential {
            Role::Main
        } else {
            Role::Accessory
        },
        essential,
        scheme: Scheme {
            sets: 3,
            reps_low: reps,
            reps_high: reps,
            rir_low: if power { None } else { Some(rir) },
            rir_high: if power { None } else { Some(rir) },
            rest_seconds: None,
            load_source,
            power,
            quality_stop: if power {
                quality_stop.map(str::to_string)
            } else {
                None
            },
        },
        permitted_patterns: candidate.pattern.clone().into_iter().collect(),
        allow_top_set: false,
        flare_override: None,
        dup: None,
        previous_choice: None,
        candidates: Vec::new(),
    }
}

/// VBT target lookup over the calibration the plan already
/// derived: recent frame first, then full history, preferring
/// lift over family over pooled scopes — the same precedence
/// the adapter's target attachment uses, so an offline
/// substitution shows the target an online one would.
fn vbt_targets(input: &ResolverInput, exercise_id: &str) -> BTreeMap<String, CatalogueVbtTarget> {
    let mut out = BTreeMap::new();
    let Some(calibration) = &input.derived_vbt else {
        return out;
    };
    let rank = |target: &VbtTargetOut| match target.scope.as_str() {
        "lift" => 0,
        "family" => 1,
        "lift_pooled" => 2,
        "family_pooled" => 3,
        _ => 4,
    };
    for reps in GRID_REPS_MIN..=GRID_REPS_MAX {
        let mut chosen: Option<&VbtTargetOut> = None;
        for frame in [calibration.recent.as_ref(), Some(&calibration.full)] {
            let Some(frame) = frame else { continue };
            let best = frame
                .targets
                .iter()
                .filter(|target| {
                    target.exercise_id == exercise_id
                        && target.rep_count == reps
                        && target.scope != "none"
                        && target.velocity_median.is_some()
                })
                .min_by_key(|target| rank(target));
            if best.is_some() {
                chosen = best;
                break;
            }
        }
        if let Some(target) = chosen {
            if let Some(median) = target.velocity_median {
                out.insert(
                    reps.to_string(),
                    CatalogueVbtTarget {
                        target_mps: median,
                        low_mps: target.velocity_low,
                        high_mps: target.velocity_high,
                        rep_count: target.rep_count,
                        rir_low: target.rir_band.0,
                        rir_high: target.rir_band.1,
                        scope: target.scope.clone(),
                        n_sets: target.n_sets,
                        n_sessions: target.n_sessions,
                    },
                );
            }
        }
    }
    out
}

/// One shape's solved cells plus the set/dose outcome the
/// reduction produced (identical at every grid point: the
/// dose cap and bodyweight set loss read no reps/RIR).
struct ShapeCells {
    shape: CatalogueShapeOut,
    sets_cap: Option<u32>,
    sets_delta: i32,
    dose_load_kg: Option<f64>,
    dose_sets_cap: Option<u32>,
    load_unknown_reason: Option<String>,
}

fn shape_cells(
    input: &ResolverInput,
    candidate: &Candidate,
    essential: bool,
    power: bool,
    quality_stop: Option<&str>,
) -> Result<ShapeCells, String> {
    let mut loads: Vec<Option<f64>> = Vec::new();
    let mut rirs: Vec<Option<u32>> = Vec::new();
    let mut outcome: Option<ShapeCells> = None;
    for reps in GRID_REPS_MIN..=GRID_REPS_MAX {
        for rir_value in GRID_RIR_MIN..=GRID_RIR_MAX {
            let rir = WorkingRir::new(rir_value).expect("grid RIR is a working RIR");
            let slot = forced_slot(candidate, essential, power, reps, rir, quality_stop);
            crate::loads::validate_load_fact(&slot, candidate)?;
            let adjusted = candidate.e1rm_basis.as_ref().map(|basis| {
                crate::modifiers::adjust(
                    basis.kg,
                    &slot,
                    candidate,
                    &input.modifiers,
                    &input.settings.modifiers,
                )
            });
            let reduced = crate::programme::reduce_slot(input, &slot, candidate, adjusted);
            let mut solved = crate::loads::solve(
                &slot,
                candidate,
                reduced.adjusted.clone(),
                reduced.effective_rir,
                reduced.load_reduction.supplied_load_ratio,
            );
            if let Some(dose) = reduced.dose {
                // The erector-dose ceiling is the load, whatever
                // the basis solved (DEC-SPINE-07).
                solved.load_kg = Some(dose.load_kg());
                solved.unknown_reason = None;
                solved.needs_load_basis = false;
            }
            if outcome.is_none() {
                outcome = Some(ShapeCells {
                    shape: CatalogueShapeOut {
                        load_kg: CellValues::Scalar(None),
                        effective_rir: CellValues::Scalar(None),
                    },
                    sets_cap: reduced.dose.map(|_| {
                        input
                            .back_flare
                            .as_ref()
                            .map_or(0, |flare| flare.erector_sets)
                    }),
                    sets_delta: if reduced.bodyweight_set_loss { -1 } else { 0 },
                    dose_load_kg: reduced.dose.map(|dose| dose.load_kg()),
                    dose_sets_cap: reduced.dose.map(|_| {
                        input
                            .back_flare
                            .as_ref()
                            .map_or(0, |flare| flare.erector_sets)
                    }),
                    load_unknown_reason: solved.unknown_reason.clone(),
                });
            }
            loads.push(solved.load_kg);
            rirs.push(solved.effective_rir.map(WorkingRir::get));
        }
    }
    let mut cells = outcome.expect("grid is non-empty");
    cells.shape = CatalogueShapeOut {
        load_kg: CellValues::from_cells(loads),
        effective_rir: CellValues::from_cells(rirs),
    };
    Ok(cells)
}

/// Derive the exact load catalogue for a prepared input whose
/// request subdocument is present. Best effort: every failure
/// is a typed error the caller returns beside the resolved
/// plan; this pass never mutates the plan input.
///
/// # Errors
/// [`CatalogueErrorOut`] when the request subdocument is
/// malformed or the derivation cannot state an exact table.
#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
pub fn derive_catalogue(input: &ResolverInput) -> Result<LoadCatalogueOut, CatalogueErrorOut> {
    let raw = input
        .catalogue
        .as_ref()
        .ok_or_else(|| CatalogueErrorOut::invalid("no catalogue request".to_string()))?;
    let request: CatalogueRequest = serde_json::from_value(raw.clone())
        .map_err(|error| CatalogueErrorOut::invalid(error.to_string()))?;
    validate_request(&request)?;
    let session_date = Date::parse_prefix(&input.session.date).ok_or_else(|| {
        CatalogueErrorOut::failed(format!(
            "session.date {:?} is not an ISO date",
            input.session.date
        ))
    })?;

    // Working copy in the forced shape: the catalogue reads
    // the same raw history/safety/policy facts as the plan,
    // with the all-taxonomy rows the request adds, and the
    // stages a forced pick neutralises switched off — no
    // deload set or RIR change, no per-lift components, no injury
    // ceiling (applied per candidate below). DUP, under-MEV,
    // trims, technique/minimum/time-fit and top-set structure
    // are never invoked by this pass.
    let mut work = input.clone();
    work.catalogue = None;
    // The plan's own deload decision stays and reduces each cell's
    // load; the RIR a cell is read at already carries the raise.
    work.deload.load_only = true;
    work.history.lift_policy.enabled = false;
    work.history.equivalents.clone_from(&request.equivalents);
    work.history
        .e1rm_applicable
        .clone_from(&request.e1rm_applicable);
    work.history.overrides.clone_from(&request.overrides);
    work.history.withdrawals.clone_from(&request.withdrawals);
    // Basis/evidence derivation filters working sets by
    // equivalents and window; continuity_sets already carries
    // every working set, so it is the exact row set those
    // derivations read for any exercise — no second copy of
    // history travels in the request. The progression decision
    // evidence also judges is discarded by the forced shape
    // (a forced pick holds its prior load), so the bounded
    // load-session window cannot move a catalogue cell.
    work.history.e1rm_sets = work.history.continuity_sets.clone();
    work.history.load_sets = work.history.continuity_sets.clone();
    work.safety
        .suitability_rows
        .clone_from(&request.suitability_rows);
    work.safety
        .constraint_rows
        .clone_from(&request.constraint_rows);
    let (safety, _modifier_flare, _back_flare) =
        crate::prepare::safety_derivation(&work.safety, &work.session.date)
            .map_err(|error| CatalogueErrorOut::invalid(error.to_string()))?;

    let mut exercises: BTreeMap<String, CatalogueEntryOut> = BTreeMap::new();
    for static_candidate in &request.exercises {
        let exercise_id = static_candidate.exercise_id.clone();
        let power = static_candidate.pattern.as_ref().is_some_and(|pattern| {
            work.safety
                .patterns
                .get(pattern)
                .is_some_and(|entry| entry.power)
        });
        // History facts, derived once per exercise.
        let basis = crate::history::derive_basis(&work, session_date, &exercise_id);
        let evidence = crate::history::derive_evidence(&work, session_date, &exercise_id);
        let last_choice_date = work
            .history
            .continuity_sets
            .iter()
            .filter(|set| {
                set.exercise_id == exercise_id
                    && Date::parse_prefix(&set.date).is_some_and(|date| date < session_date)
            })
            .map(|set| set.date.clone())
            .max();

        let mut shapes: Vec<Option<ShapeCells>> = Vec::new();
        let mut unavailable: Option<(String, Option<String>)> = None;
        let mut load_source = String::new();
        for essential in [true, false] {
            let mut candidate = static_candidate.clone();
            candidate.e1rm_basis.clone_from(&basis.basis);
            candidate.decay_factor = basis.decay_factor;
            candidate.last_choice_date.clone_from(&last_choice_date);
            safety.apply(&work.safety, &mut candidate, essential, power, None);
            // Forced-shape neutralisation: the injury ceiling
            // and per-lift step never apply to a forced pick.
            candidate.load_adjustment.injury_ceiling = 1.0;
            candidate.load_adjustment.lift_components.clear();
            candidate.continuity = crate::prepare::continuity_anchor(
                &work.session.date,
                candidate.last_choice_date.as_deref(),
                candidate.e1rm_basis.as_ref(),
            );
            let slot = forced_slot(
                &candidate,
                essential,
                power,
                GRID_REPS_MIN,
                WorkingRir::ZERO,
                request.quality_stop.as_deref(),
            );
            candidate.load_fact = crate::history::derive_load_fact(&slot, &candidate, &evidence);
            load_source = candidate.load_fact.kind.as_str().to_string();

            if unavailable.is_none() {
                if let Some((reason, detail)) =
                    crate::eligibility::exclusion(&slot, &candidate, work.settings.eligibility)
                {
                    unavailable = Some((reason.as_str().to_string(), detail));
                } else if candidate.spinal_cost.is_none() {
                    // Search-pruned online, never assumed zero:
                    // feasibility cannot be proved.
                    unavailable = Some((
                        "spinal_cost_unknown".to_string(),
                        Some(
                            "its spinal cost is unknown, so feasibility cannot be proved"
                                .to_string(),
                        ),
                    ));
                }
            }
            if unavailable.is_some() {
                shapes.push(None);
                continue;
            }
            match shape_cells(
                &work,
                &candidate,
                essential,
                power,
                request.quality_stop.as_deref(),
            ) {
                Ok(cells) => shapes.push(Some(cells)),
                Err(message) => {
                    unavailable = Some(("load_fact_invalid".to_string(), Some(message)));
                    shapes.push(None);
                }
            }
        }

        let targets = vbt_targets(input, &exercise_id);
        let entry = if let Some((reason, detail)) = unavailable {
            CatalogueEntryOut {
                available: false,
                unavailable_reason: Some(reason),
                unavailable_detail: detail,
                bodyweight: static_candidate.bodyweight,
                power,
                time_based: static_candidate.time_based,
                increment_kg: static_candidate.rounding_increment_kg,
                load_source,
                load_unknown_reason: None,
                sets_cap: None,
                sets_delta: 0,
                dose_load_kg: None,
                dose_sets_cap: None,
                essential: None,
                accessory: None,
                vbt_targets: targets,
            }
        } else {
            let mut shapes = shapes.into_iter();
            let essential_cells = shapes.next().flatten().ok_or_else(|| {
                CatalogueErrorOut::failed(format!(
                    "catalogue derivation produced no essential cells for {exercise_id:?}"
                ))
            })?;
            let accessory_cells = shapes.next().flatten().ok_or_else(|| {
                CatalogueErrorOut::failed(format!(
                    "catalogue derivation produced no accessory cells for {exercise_id:?}"
                ))
            })?;
            if essential_cells.sets_cap != accessory_cells.sets_cap
                || essential_cells.sets_delta != accessory_cells.sets_delta
                || essential_cells.dose_load_kg != accessory_cells.dose_load_kg
            {
                return Err(CatalogueErrorOut::failed(format!(
                    "catalogue set/dose outcome differs by shape for {exercise_id:?}; \
                     the contract states one outcome per exercise"
                )));
            }
            let accessory = if accessory_cells.shape == essential_cells.shape {
                None
            } else {
                Some(accessory_cells.shape)
            };
            CatalogueEntryOut {
                available: true,
                unavailable_reason: None,
                unavailable_detail: None,
                bodyweight: static_candidate.bodyweight,
                power,
                time_based: static_candidate.time_based,
                increment_kg: static_candidate.rounding_increment_kg,
                load_source,
                load_unknown_reason: essential_cells.load_unknown_reason,
                sets_cap: essential_cells.sets_cap,
                sets_delta: essential_cells.sets_delta,
                dose_load_kg: essential_cells.dose_load_kg,
                dose_sets_cap: essential_cells.dose_sets_cap,
                essential: Some(essential_cells.shape),
                accessory,
                vbt_targets: targets,
            }
        };
        exercises.insert(exercise_id, entry);
    }

    Ok(LoadCatalogueOut {
        catalogue_version: CATALOGUE_VERSION.to_string(),
        as_of: input.session.date.clone(),
        grid: CatalogueGrid {
            reps_min: GRID_REPS_MIN,
            reps_max: GRID_REPS_MAX,
            rir_min: GRID_RIR_MIN,
            rir_max: GRID_RIR_MAX,
        },
        exercises,
    })
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{
        ConstraintSeverity, E1rmOverrideRow, E1rmWithdrawalRow, PatternPolicy, Role, Scheme,
        SlotInput, SuitabilityRow, SymptomRow,
    };
    use crate::output::ResolverOutput;
    use crate::test_support::{candidate, history_set, input, rir};

    fn request(exercises: Vec<Candidate>) -> CatalogueRequest {
        CatalogueRequest {
            exercises,
            equivalents: BTreeMap::new(),
            e1rm_applicable: BTreeMap::from([("a".to_string(), true), ("b".to_string(), true)]),
            overrides: Vec::new(),
            withdrawals: Vec::new(),
            suitability_rows: Vec::new(),
            constraint_rows: Vec::new(),
            quality_stop: Some("stop when quality drops".to_string()),
        }
    }

    /// Derive a catalogue from a mutated synthetic document.
    /// History/safety rows are stated on the document (the plan
    /// facts the catalogue reuses); the request carries the
    /// all-taxonomy facts.
    fn catalogue(
        mut doc: ResolverInput,
        mut req: CatalogueRequest,
        mutate_request: impl FnOnce(&mut CatalogueRequest),
    ) -> LoadCatalogueOut {
        mutate_request(&mut req);
        doc.catalogue = Some(serde_json::to_value(req).unwrap());
        let prepared = crate::prepare::prepare(&doc).unwrap();
        derive_catalogue(&prepared).unwrap()
    }

    fn doc_with_history(sets: Vec<crate::input::HistorySet>) -> ResolverInput {
        let mut doc = input();
        doc.history.continuity_sets = sets;
        doc
    }

    fn cell(
        entry: &CatalogueEntryOut,
        essential: bool,
        reps: u32,
        rir: u32,
    ) -> (Option<f64>, Option<u32>) {
        let shape = if essential {
            entry.essential.as_ref().unwrap()
        } else {
            entry
                .accessory
                .as_ref()
                .or(entry.essential.as_ref())
                .unwrap()
        };
        (
            shape.load_kg.get(reps, rir).unwrap(),
            shape.effective_rir.get(reps, rir).unwrap(),
        )
    }

    #[test]
    fn no_history_is_a_null_entry_not_an_invented_load() {
        let cat = catalogue(
            doc_with_history(Vec::new()),
            request(vec![candidate("a", "squat")]),
            |_| {},
        );
        let entry = &cat.exercises["a"];
        assert!(entry.available);
        assert_eq!(entry.load_source, "unknown");
        assert_eq!(entry.load_unknown_reason.as_deref(), Some("no_e1rm_basis"));
        assert_eq!(cell(entry, true, 5, 2), (None, Some(2)));
        assert_eq!(entry.essential.as_ref().unwrap().load_kg.get(21, 2), None);
        assert_eq!(entry.essential.as_ref().unwrap().load_kg.get(5, 6), None);
        // Constant cells broadcast as scalars.
        assert!(matches!(
            entry.essential.as_ref().unwrap().load_kg,
            CellValues::Scalar(None)
        ));
    }

    #[test]
    fn malformed_request_is_a_typed_error() {
        let mut doc = input();
        doc.catalogue = Some(serde_json::json!({"exercises": "nope"}));
        let prepared = crate::prepare::prepare(&doc).unwrap();
        let error = derive_catalogue(&prepared).unwrap_err();
        assert_eq!(error.code, "catalogue_request_invalid");
    }

    #[test]
    fn duplicate_exercise_ids_are_a_typed_error() {
        let mut doc = input();
        let req = request(vec![candidate("a", "squat"), candidate("a", "squat")]);
        doc.catalogue = Some(serde_json::to_value(req).unwrap());
        let prepared = crate::prepare::prepare(&doc).unwrap();
        assert_eq!(
            derive_catalogue(&prepared).unwrap_err().code,
            "catalogue_request_invalid"
        );
    }

    /// The acceptance oracle: catalogue cells equal the loads
    /// the forced-substitution resolve prescribes for the same
    /// shape, essential and accessory, across the grid.
    #[test]
    fn cells_match_the_forced_substitution_resolve() {
        let sets = vec![history_set(
            1,
            "a",
            "2027-01-03",
            Some(100.0),
            Some(5.0),
            Some(2.0),
        )];
        let cat = catalogue(
            doc_with_history(sets.clone()),
            request(vec![candidate("a", "squat")]),
            |_| {},
        );
        let entry = &cat.exercises["a"];
        assert_eq!(entry.load_source, "e1rm");
        for essential in [true, false] {
            for (reps, rir_value) in [(1, 0), (3, 1), (5, 2), (8, 3), (12, 2), (20, 5)] {
                let mut doc = doc_with_history(sets.clone());
                // The forced export bounds e1rm/load rows to the
                // candidate; state them as the exporter does.
                doc.history.e1rm_sets = sets.clone();
                doc.history.load_sets = sets.clone();
                doc.slots = vec![SlotInput {
                    group_shape: Vec::new(),
                    id: "swap-0".to_string(),
                    role: if essential {
                        Role::Main
                    } else {
                        Role::Accessory
                    },
                    essential,
                    scheme: Scheme {
                        sets: 3,
                        reps_low: reps,
                        reps_high: reps,
                        rir_low: Some(rir(rir_value)),
                        rir_high: Some(rir(rir_value)),
                        rest_seconds: None,
                        load_source: LoadSource::E1rm,
                        power: false,
                        quality_stop: None,
                    },
                    permitted_patterns: vec!["squat".to_string()],
                    allow_top_set: false,
                    flare_override: None,
                    dup: None,
                    previous_choice: None,
                    candidates: vec![candidate("a", "squat")],
                }];
                doc.constraints.required_patterns = vec!["squat".to_string()];
                let output = crate::resolve(&doc).unwrap();
                let ResolverOutput::Resolved { assignment, .. } = output else {
                    panic!("forced resolve must resolve");
                };
                assert_eq!(assignment.len(), 1);
                assert_eq!(
                    cell(entry, essential, reps, rir_value),
                    (
                        assignment[0].load_kg,
                        assignment[0].effective_rir.map(|value| value.get())
                    ),
                    "essential={essential} reps={reps} rir={rir_value}"
                );
            }
        }
        // e1RM-solved: load falls as reps/RIR rise (the v1
        // scalar could not state this).
        assert!(cell(entry, true, 3, 1).0 > cell(entry, true, 12, 2).0);
    }

    #[test]
    fn latest_load_is_constant_across_the_grid() {
        // Basis aged out of the e1RM window: prior load reused
        // verbatim at every reps/RIR (scalar broadcast).
        let sets = vec![history_set(
            1,
            "a",
            "2026-09-01",
            Some(80.0),
            Some(5.0),
            Some(2.0),
        )];
        let cat = catalogue(
            doc_with_history(sets),
            request(vec![candidate("a", "squat")]),
            |_| {},
        );
        let entry = &cat.exercises["a"];
        assert_eq!(entry.load_source, "latest_load");
        assert_eq!(cell(entry, true, 1, 0).0, cell(entry, true, 20, 5).0);
        assert!(matches!(
            entry.essential.as_ref().unwrap().load_kg,
            CellValues::Scalar(Some(_))
        ));
    }

    #[test]
    fn override_and_withdrawal_move_the_basis() {
        let override_row = E1rmOverrideRow {
            override_id: 1,
            exercise_id: "a".to_string(),
            e1rm_kg: 150.0,
            effective_from: "2027-01-01".to_string(),
            expires_on: None,
            created_at: "2027-01-01".to_string(),
        };
        let cat = catalogue(
            doc_with_history(Vec::new()),
            request(vec![candidate("a", "squat")]),
            |req| req.overrides = vec![override_row.clone()],
        );
        let with_override = cell(&cat.exercises["a"], true, 5, 2).0;
        assert!(with_override.is_some());

        let cat = catalogue(
            doc_with_history(Vec::new()),
            request(vec![candidate("a", "squat")]),
            |req| {
                req.overrides = vec![override_row];
                req.withdrawals = vec![E1rmWithdrawalRow {
                    withdrawal_id: 1,
                    exercise_id: "a".to_string(),
                    effective_from: "2027-01-02".to_string(),
                    created_at: "2027-01-02".to_string(),
                }];
            },
        );
        assert_eq!(cell(&cat.exercises["a"], true, 5, 2).0, None);
    }

    #[test]
    fn decay_reduces_an_old_basis() {
        // Same set, recent vs 60 days old (inside the 84-day
        // window, past the 21-day decay grace).
        let recent = catalogue(
            doc_with_history(vec![history_set(
                1,
                "a",
                "2027-01-03",
                Some(100.0),
                Some(5.0),
                Some(2.0),
            )]),
            request(vec![candidate("a", "squat")]),
            |_| {},
        );
        let old = catalogue(
            doc_with_history(vec![history_set(
                1,
                "a",
                "2026-11-05",
                Some(100.0),
                Some(5.0),
                Some(2.0),
            )]),
            request(vec![candidate("a", "squat")]),
            |_| {},
        );
        assert!(
            cell(&old.exercises["a"], true, 5, 2).0 < cell(&recent.exercises["a"], true, 5, 2).0
        );
    }

    #[test]
    fn continuity_gap_adds_rir_and_bodyweight_loses_a_set() {
        // Last performed 40 days ago: continuity adds RIR (and
        // a factor) the scalar contract could not state.
        let sets = vec![history_set(
            1,
            "a",
            "2026-11-25",
            Some(100.0),
            Some(5.0),
            Some(2.0),
        )];
        let cat = catalogue(
            doc_with_history(sets),
            request(vec![candidate("a", "squat")]),
            |_| {},
        );
        let entry = &cat.exercises["a"];
        assert!(cell(entry, true, 5, 0).1.unwrap() > 0);

        let mut bodyweight = candidate("a", "squat");
        bodyweight.bodyweight = true;
        bodyweight.loadable = false;
        let sets = vec![history_set(
            1,
            "a",
            "2026-11-25",
            Some(0.0),
            Some(8.0),
            Some(2.0),
        )];
        let cat = catalogue(doc_with_history(sets), request(vec![bodyweight]), |_| {});
        let entry = &cat.exercises["a"];
        assert!(entry.bodyweight);
        assert_eq!(entry.sets_delta, -1);
        assert_eq!(cell(entry, true, 8, 2).0, Some(0.0));
    }

    #[test]
    fn flare_hold_and_direct_erector_dose_are_exact() {
        let mut doc = doc_with_history(vec![history_set(
            1,
            "a",
            "2027-01-03",
            Some(100.0),
            Some(5.0),
            Some(2.0),
        )]);
        doc.safety.symptom_rows = vec![SymptomRow {
            log_id: 1,
            region: "low_back".to_string(),
            logged_on: "2027-01-03".to_string(),
            recorded_on: "2027-01-03".to_string(),
            timing: "morning".to_string(),
            level: 3,
            attributed_session_id: None,
            attributed_exercise_id: None,
            attribution_confidence: None,
        }];
        let mut erector = candidate("b", "squat");
        erector.direct_erector = true;
        let cat = catalogue(doc, request(vec![candidate("a", "squat"), erector]), |_| {});
        // Essential hold: RIR floored by the flare policy.
        let held = &cat.exercises["a"];
        assert!(cell(held, true, 5, 0).1.unwrap() >= 3);
        // Direct erector: dose ceiling load + set cap, stated.
        let dose = &cat.exercises["b"];
        assert_eq!(dose.dose_load_kg, Some(0.0));
        assert_eq!(dose.dose_sets_cap, Some(2));
        assert_eq!(dose.sets_cap, Some(2));
        assert_eq!(cell(dose, true, 5, 2).0, Some(0.0));
        assert_eq!(cell(dose, false, 5, 2).0, Some(0.0));
    }

    #[test]
    fn power_and_time_based_shapes_carry_no_rir_target() {
        let mut doc = doc_with_history(vec![history_set(
            1,
            "a",
            "2027-01-03",
            Some(60.0),
            Some(3.0),
            Some(2.0),
        )]);
        doc.safety.patterns.insert(
            "jump".to_string(),
            PatternPolicy {
                enabled: true,
                power: true,
            },
        );
        let mut power = candidate("a", "jump");
        power.bodyweight = true;
        let cat = catalogue(doc, request(vec![power]), |_| {});
        let entry = &cat.exercises["a"];
        assert!(entry.power);
        assert_eq!(cell(entry, true, 3, 0), (Some(0.0), None));

        let mut timed = candidate("a", "squat");
        timed.time_based = true;
        timed.bodyweight = true;
        let cat = catalogue(doc_with_history(Vec::new()), request(vec![timed]), |_| {});
        let entry = &cat.exercises["a"];
        assert!(entry.time_based);
        assert_eq!(entry.load_source, "time_based");
        assert_eq!(cell(entry, true, 5, 2).0, Some(0.0));
    }

    #[test]
    fn unavailable_exercises_state_their_typed_reason() {
        // Suitability refusal.
        let cat = catalogue(
            doc_with_history(Vec::new()),
            request(vec![candidate("a", "squat")]),
            |req| {
                req.suitability_rows = vec![SuitabilityRow {
                    exercise_id: "a".to_string(),
                    rated_on: "2027-01-01".to_string(),
                    can_do: Some(false),
                    will_do: Some(true),
                    feels_bad: Some(false),
                }];
            },
        );
        let entry = &cat.exercises["a"];
        assert!(!entry.available);
        assert_eq!(entry.unavailable_reason.as_deref(), Some("cannot_do"));
        assert!(entry.essential.is_none());

        // Unknown spinal cost: feasibility cannot be proved.
        let mut unknown_cost = candidate("a", "squat");
        unknown_cost.spinal_cost = None;
        let cat = catalogue(
            doc_with_history(Vec::new()),
            request(vec![unknown_cost]),
            |_| {},
        );
        assert_eq!(
            cat.exercises["a"].unavailable_reason.as_deref(),
            Some("spinal_cost_unknown")
        );

        // Disabled pattern.
        let mut doc = doc_with_history(Vec::new());
        doc.safety.patterns.insert(
            "squat".to_string(),
            PatternPolicy {
                enabled: false,
                power: false,
            },
        );
        let cat = catalogue(doc, request(vec![candidate("a", "squat")]), |_| {});
        assert_eq!(
            cat.exercises["a"].unavailable_reason.as_deref(),
            Some("pattern_disabled")
        );

        // Hard-exclude constraint veto.
        let cat = catalogue(
            doc_with_history(Vec::new()),
            request(vec![candidate("a", "squat")]),
            |req| {
                req.constraint_rows = vec![crate::input::ConstraintRow {
                    constraint_id: 7,
                    kind: "injury".to_string(),
                    region: "low_back".to_string(),
                    severity: ConstraintSeverity::HardExclude,
                    since: Some("2026-12-01".to_string()),
                    recorded_on: "2026-12-01".to_string(),
                    settled_on: None,
                    retired: false,
                    supersedes_constraint_id: None,
                    forbidden_exercises: vec!["a".to_string()],
                    forbidden_patterns: Vec::new(),
                }];
            },
        );
        assert_eq!(
            cat.exercises["a"].unavailable_reason.as_deref(),
            Some("constraint_veto")
        );
    }

    #[test]
    fn vbt_targets_are_by_rep_count_from_the_plan_calibration() {
        // Twelve velocity sets over three sessions at 5 reps:
        // the calibration states a 5-rep target and no other.
        let mut sets = Vec::new();
        for date in ["2026-12-07", "2026-12-14", "2026-12-21"] {
            for _ in 0..4 {
                let mut set = history_set(
                    u64::try_from(sets.len() + 1).unwrap(),
                    "a",
                    date,
                    Some(100.0),
                    Some(5.0),
                    Some(2.0),
                );
                set.velocity_mps = Some(0.50);
                sets.push(set);
            }
        }
        let mut doc = doc_with_history(sets.clone());
        doc.history.vbt_sets = sets;
        doc.history
            .vbt_policy
            .family_by_exercise
            .insert("a".to_string(), Some("squat".to_string()));
        let cat = catalogue(doc, request(vec![candidate("a", "squat")]), |_| {});
        let targets = &cat.exercises["a"].vbt_targets;
        assert_eq!(targets.len(), 1, "targets: {targets:?}");
        assert_eq!(targets["5"].rep_count, 5);
        assert!((targets["5"].target_mps - 0.50).abs() < 1e-9);
    }

    #[test]
    fn resolve_attaches_catalogue_only_when_requested_and_never_fails_the_plan() {
        // No request: no catalogue, no error.
        let output = crate::resolve(&input()).unwrap();
        let ResolverOutput::Resolved {
            load_catalogue,
            load_catalogue_error,
            ..
        } = output
        else {
            panic!("synthetic input resolves");
        };
        assert!(load_catalogue.is_none());
        assert!(load_catalogue_error.is_none());

        // Valid request: catalogue attached in the same call.
        let mut doc = input();
        doc.catalogue = Some(serde_json::to_value(request(vec![candidate("a", "squat")])).unwrap());
        let output = crate::resolve(&doc).unwrap();
        let ResolverOutput::Resolved {
            load_catalogue,
            load_catalogue_error,
            ..
        } = output
        else {
            panic!("synthetic input resolves");
        };
        assert!(load_catalogue.is_some());
        assert!(load_catalogue_error.is_none());

        // Malformed request: plan still resolves, typed error
        // beside it, catalogue omitted (best effort).
        let mut doc = input();
        doc.catalogue = Some(serde_json::json!({"exercises": []}));
        let output = crate::resolve(&doc).unwrap();
        let ResolverOutput::Resolved {
            assignment,
            load_catalogue,
            load_catalogue_error,
            ..
        } = output
        else {
            panic!("catalogue failure must not fail the plan");
        };
        assert_eq!(assignment.len(), 1);
        assert!(load_catalogue.is_none());
        assert_eq!(
            load_catalogue_error.unwrap().code,
            "catalogue_request_invalid"
        );
    }

    #[test]
    fn accessory_identical_to_essential_is_omitted() {
        let sets = vec![history_set(
            1,
            "a",
            "2027-01-03",
            Some(100.0),
            Some(5.0),
            Some(2.0),
        )];
        let cat = catalogue(
            doc_with_history(sets),
            request(vec![candidate("a", "squat")]),
            |_| {},
        );
        assert!(cat.exercises["a"].accessory.is_none());
        assert!(cat.exercises["a"].available);
    }
}

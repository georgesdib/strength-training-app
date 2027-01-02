//! Core derivation of training-history facts from raw rows
//! (schema v21, issue #98 PR 3; dwell counters are supplied by the
//! adapter at schema v22).
//!
//! The adapter extracts bounded raw records per derivation (see
//! [`HistoryInput`]) and supplies the resolved YAML policy; this
//! pass consumes the supplied dwell counter and derives the last-used
//! date, the e1RM basis and its decay factor, the typed load fact with
//! the PRG-DP-001 progression decision, the per-lift performance
//! components (including the VBT calibration median they judge
//! velocity against) and the continuity calibration fit, before
//! selection runs. No derived history fact is on the wire.
//!
//! Principles, stated once here:
//!
//! * Missing data is unknown, never optimistic: no basis is an
//!   explicit unknown load fact, an unavailable component is
//!   absent, an under-powered calibration band keeps the fixed
//!   multiplier with its reason stated.
//! * One owner per signal: decay owns basis ageing, continuity
//!   owns the long-gap absence (decay suspends at the medium
//!   band so the absence is not counted twice), dwell owns
//!   repetition, the per-lift components own recent performance.
//! * Every number that can move a prescription arrives in the
//!   document from YAML, the e1RM rep caps included
//!   (`history.e1rm_policy.max_reliable_reps`/`max_usable_reps`).
//!   What remains compiled in is mechanism or methodology
//!   definition, named at its definition: the Epley divisor
//!   (in `loads`), the MAD-to-sigma scale, and the bootstrap
//!   generator.

use std::collections::{BTreeMap, BTreeSet};

use crate::dates::Date;
use crate::input::{
    AboveTypical, Candidate, ContinuityBandEstimate, ContinuityBandStatus, ContinuityBands,
    ContinuityCalibration, ContinuityPolicy, E1rmBasis, E1rmPolicy, E1rmQuality, E1rmSelector,
    HistoryInput, HistorySet, LoadFact, LoadFactKind, LoadSource, LoadUnknownReason,
    ProgressionDecision, ResolverInput, SetFlag, SlotInput, VbtHistoryInput, VbtInput, VbtPolicy,
};
use crate::loads::round_down;
use crate::read_only_history::ContinuityTiers;
use crate::rir::WorkingRir;
use crate::vbt_targets::{derive_vbt, VbtCalibration, VbtDerived};
use crate::volume_history::HistoryCutoff;
use crate::ResolveError;

/// Median-absolute-deviation scale making MAD comparable to a
/// standard deviation under normality. Arithmetic definition.
const MAD_TO_SIGMA: f64 = 1.4826;

fn invalid(message: impl Into<String>) -> ResolveError {
    ResolveError::InvalidInput {
        message: message.into(),
    }
}

pub(crate) fn median(values: &[f64]) -> Option<f64> {
    if values.is_empty() {
        return None;
    }
    let mut ordered = values.to_vec();
    ordered.sort_by(f64::total_cmp);
    let mid = ordered.len() / 2;
    if ordered.len() % 2 == 1 {
        Some(ordered[mid])
    } else {
        Some(ordered[mid - 1].midpoint(ordered[mid]))
    }
}

pub(crate) fn mad(values: &[f64]) -> Option<f64> {
    let centre = median(values)?;
    let deviations: Vec<f64> = values.iter().map(|value| (value - centre).abs()).collect();
    median(&deviations).map(|raw| raw * MAD_TO_SIGMA)
}

fn clamp01(value: f64) -> f64 {
    value.clamp(0.0, 1.0)
}

/// Round to four decimals, ties to even: the stated precision
/// of calibrated factors and velocity medians.
pub(crate) fn round4(value: f64) -> f64 {
    (value * 10_000.0).round_ties_even() / 10_000.0
}

/// RIR classification of one recorded cell: effort values are
/// the working scale after rounding (ties to even, as recorded
/// half values state the nearer effort); the warm-up marker and
/// anything else is missing. Returns the typed working RIR
/// when the cell is an effort rating, so no caller restates
/// the scale's bounds.
fn effort_rir(rir: Option<f64>) -> Option<WorkingRir> {
    let value = rir?;
    if !value.is_finite() {
        return None;
    }
    let rounded = value.round_ties_even();
    if rounded < 0.0 {
        return None;
    }
    #[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
    WorkingRir::new(rounded as u32)
}

pub(crate) fn rir_within(rir: Option<f64>, low: WorkingRir, high: WorkingRir) -> bool {
    effort_rir(rir).is_some_and(|value| value >= low && value <= high)
}

/// The e1RM one set supports, with its quality, or `None` when
/// the set cannot state one: not e1RM-applicable, no positive
/// load, or reps outside the usable range. A usable effort RIR
/// folds into the rep count; a warm-up/missing RIR contributes
/// no adjustment.
pub(crate) fn set_e1rm(
    set: &HistorySet,
    applicable: bool,
    policy: &E1rmPolicy,
) -> Option<(f64, E1rmQuality)> {
    let kg = set_e1rm_kg(
        set.load_kg,
        set.reps,
        set.rir,
        applicable,
        policy.max_usable_reps,
    )?;
    let reps = set.reps.expect("a stated e1RM implies stated reps");
    let quality = if reps <= f64::from(policy.max_reliable_reps) {
        E1rmQuality::Ok
    } else {
        E1rmQuality::Degraded
    };
    Some((kg, quality))
}

/// The e1RM one set supports, without its quality class: the
/// spinal-intensity derivations judge load against this estimate
/// and read no quality, so they take the usable-reps cap alone
/// rather than the whole basis policy. One Epley definition:
/// [`set_e1rm`] is this plus the reliable-reps classification.
pub(crate) fn set_e1rm_kg(
    load_kg: Option<f64>,
    reps: Option<f64>,
    rir: Option<f64>,
    applicable: bool,
    max_usable_reps: u32,
) -> Option<f64> {
    if !applicable {
        return None;
    }
    let load = load_kg?;
    let reps = reps?;
    if !load.is_finite()
        || load <= 0.0
        || !reps.is_finite()
        || reps <= 0.0
        || reps > f64::from(max_usable_reps)
    {
        return None;
    }
    let rir = match rir {
        Some(value)
            if effort_rir(Some(value)).is_some()
                && (0.0..=f64::from(WorkingRir::MAX.get())).contains(&value) =>
        {
            value
        }
        _ => 0.0,
    };
    Some(load * crate::loads::epley_denominator_f64(reps, rir))
}

/// The VBT calibration's view of a history document. The full and narrow
/// inputs implement one trait so the target ladder has a single owner.
pub(crate) trait VbtHistory {
    fn e1rm_applicable(&self) -> &BTreeMap<String, bool>;
    fn e1rm_policy(&self) -> &E1rmPolicy;
    fn vbt_policy(&self) -> &VbtPolicy;
    fn vbt_sets(&self) -> &[HistorySet];
}

impl VbtHistory for HistoryInput {
    fn e1rm_applicable(&self) -> &BTreeMap<String, bool> {
        &self.e1rm_applicable
    }

    fn e1rm_policy(&self) -> &E1rmPolicy {
        &self.e1rm_policy
    }

    fn vbt_policy(&self) -> &VbtPolicy {
        &self.vbt_policy
    }

    fn vbt_sets(&self) -> &[HistorySet] {
        &self.vbt_sets
    }
}

impl VbtHistory for VbtHistoryInput {
    fn e1rm_applicable(&self) -> &BTreeMap<String, bool> {
        &self.e1rm_applicable
    }

    fn e1rm_policy(&self) -> &E1rmPolicy {
        &self.e1rm_policy
    }

    fn vbt_policy(&self) -> &VbtPolicy {
        &self.vbt_policy
    }

    fn vbt_sets(&self) -> &[HistorySet] {
        &self.vbt_sets
    }
}

pub(crate) fn applicable<H: VbtHistory + ?Sized>(history: &H, exercise_id: &str) -> bool {
    history
        .e1rm_applicable()
        .get(exercise_id)
        .copied()
        .unwrap_or(false)
}

fn in_equivalents(history: &HistoryInput, candidate: &str, exercise_id: &str) -> bool {
    exercise_id == candidate
        || history
            .equivalents
            .get(candidate)
            .is_some_and(|list| list.iter().any(|id| id == exercise_id))
}

fn parse_date(value: &str, where_: &str) -> Result<Date, ResolveError> {
    Date::parse_prefix(value).ok_or_else(|| {
        invalid(format!(
            "history {where_} date {value:?} is not an ISO date"
        ))
    })
}

/// Continuity policy range checks shared by both documents.
pub(crate) fn validate_continuity_policy(
    continuity: &ContinuityPolicy,
) -> Result<(), ResolveError> {
    if !continuity.confidence.is_finite()
        || continuity.confidence <= 0.0
        || continuity.confidence >= 1.0
        || !continuity.max_ci_width.is_finite()
        || continuity.max_ci_width < 0.0
        || !continuity.factor_floor.is_finite()
        || !(0.0..=1.0).contains(&continuity.factor_floor)
        || !continuity.min_ratio.is_finite()
        || !continuity.max_ratio.is_finite()
        || continuity.min_ratio > continuity.max_ratio
    {
        return Err(invalid(
            "history.continuity_policy is out of range".to_string(),
        ));
    }
    Ok(())
}

fn validate_rows(rows: &[HistorySet], list: &str) -> Result<(), ResolveError> {
    let mut seen = BTreeSet::new();
    for row in rows {
        if !seen.insert(row.set_id) {
            return Err(invalid(format!(
                "history.{list} repeats set_id {}",
                row.set_id
            )));
        }
        parse_date(&row.date, list)?;
        for (name, value) in [
            ("load_kg", row.load_kg),
            ("reps", row.reps),
            ("rir", row.rir),
            ("velocity_mps", row.velocity_mps),
        ] {
            if value.is_some_and(|value| !value.is_finite()) {
                return Err(invalid(format!(
                    "history.{list} set {} {name} is not finite",
                    row.set_id
                )));
            }
        }
    }
    Ok(())
}

fn validate_e1rm_policy(e1rm: &E1rmPolicy) -> Result<(), ResolveError> {
    if e1rm.source == E1rmSelector::Override {
        return Err(invalid(
            "history.e1rm_policy.source must name a set selector, not override".to_string(),
        ));
    }
    if e1rm.max_reliable_reps == 0 || e1rm.max_reliable_reps > e1rm.max_usable_reps {
        return Err(invalid(
            "history.e1rm_policy rep caps must be positive with reliable within usable".to_string(),
        ));
    }
    if e1rm.window_days == 0 || e1rm.robust_window_days > e1rm.window_days {
        return Err(invalid(
            "history.e1rm_policy windows must be positive with robust within window".to_string(),
        ));
    }
    let decay = &e1rm.decay;
    if !decay.grace_days.is_finite()
        || decay.grace_days < 0.0
        || !decay.weekly_decay.is_finite()
        || decay.weekly_decay < 0.0
        || !decay.max_decay.is_finite()
        || !(0.0..=1.0).contains(&decay.max_decay)
    {
        return Err(invalid(
            "history.e1rm_policy.decay is out of range".to_string(),
        ));
    }
    Ok(())
}

fn validate_vbt_policy(vbt: &VbtPolicy) -> Result<(), ResolveError> {
    if vbt.reps_min == 0
        || vbt.reps_min > vbt.reps_max
        || vbt.fit_rir_low > vbt.fit_rir_high
        || vbt.min_sets_lift == 0
        || vbt.min_sessions_lift == 0
        || vbt.min_sets_family == 0
        || vbt.min_distinct_loads == 0
        || vbt.outlier_min_group == 0
        || vbt.pooled_min_sets_per_rep == 0
        || vbt.min_distinct_reps == 0
        || !vbt.outlier_k.is_finite()
        || vbt.outlier_k <= 0.0
        || !vbt.min_load_span.is_finite()
        || !(0.0..=1.0).contains(&vbt.min_load_span)
        || !vbt.min_load_fraction.is_finite()
        || !(0.0..=1.0).contains(&vbt.min_load_fraction)
    {
        return Err(invalid("history.vbt_policy is out of range".to_string()));
    }
    Ok(())
}

/// Validate the narrow VBT calibration document and return its session date.
///
/// # Errors
/// [`ResolveError::InvalidInput`] when the date, policy or any row is malformed.
pub(crate) fn validate_vbt_input(input: &VbtInput) -> Result<Date, ResolveError> {
    let session_date = parse_date(&input.session.date, "session")?;
    validate_e1rm_policy(&input.history.e1rm_policy)?;
    validate_vbt_policy(&input.history.vbt_policy)?;
    validate_rows(&input.history.vbt_sets, "vbt_sets")?;
    Ok(session_date)
}

#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
fn validate(out: &ResolverInput) -> Result<Date, ResolveError> {
    let history = &out.history;
    let session_date = parse_date(&out.session.date, "session")?;
    validate_e1rm_policy(&history.e1rm_policy)?;
    if history.progression_policy.window_sessions == 0 {
        return Err(invalid(
            "history.progression_policy.window_sessions must be positive".to_string(),
        ));
    }
    validate_vbt_policy(&history.vbt_policy)?;
    validate_continuity_policy(&history.continuity_policy)?;
    let load_adjustment = &out.settings.load_adjustment;
    if !load_adjustment.lift_e1rm_tolerance.is_finite()
        || load_adjustment.lift_e1rm_tolerance <= 0.0
        || !load_adjustment.lift_velocity_tolerance.is_finite()
        || load_adjustment.lift_velocity_tolerance <= 0.0
        || !load_adjustment.lift_rir_reference.is_finite()
    {
        return Err(invalid(
            "settings.load_adjustment lift component policy is out of range".to_string(),
        ));
    }
    for (exercise_id, days) in &history.candidate_days {
        for day in days {
            parse_date(day, &format!("candidate_days[{exercise_id}]"))?;
        }
    }
    validate_rows(&history.e1rm_sets, "e1rm_sets")?;
    validate_rows(&history.load_sets, "load_sets")?;
    validate_rows(&history.lift_sets, "lift_sets")?;
    validate_rows(&history.vbt_sets, "vbt_sets")?;
    validate_rows(&history.continuity_sets, "continuity_sets")?;
    for row in &history.overrides {
        parse_date(&row.effective_from, "overrides")?;
        if let Some(expires) = &row.expires_on {
            parse_date(expires, "overrides")?;
        }
        if !row.e1rm_kg.is_finite() || row.e1rm_kg <= 0.0 {
            return Err(invalid(format!(
                "history override {} e1rm_kg must be finite and positive",
                row.override_id
            )));
        }
    }
    for row in &history.withdrawals {
        parse_date(&row.effective_from, "withdrawals")?;
    }
    Ok(session_date)
}

/// Age-decay factor under the supplied policy. A training gap
/// reaching the continuity medium band suspends decay entirely:
/// continuity owns that absence.
fn decay_factor(out: &ResolverInput, session_date: Date, age_days: f64) -> f64 {
    if let Some(last) = out
        .calendar
        .last_session_date
        .as_deref()
        .and_then(Date::parse_prefix)
    {
        let gap = session_date.days_between(last);
        if gap >= i64::from(out.settings.modifiers.continuity_medium_gap_days) {
            return 1.0;
        }
    }
    let decay = &out.history.e1rm_policy.decay;
    if !decay.apply || age_days <= decay.grace_days {
        return 1.0;
    }
    let weeks = (age_days - decay.grace_days) / 7.0;
    (1.0 - decay.weekly_decay * weeks).max(1.0 - decay.max_decay)
}

pub(crate) struct BasisFacts {
    pub(crate) basis: Option<E1rmBasis>,
    pub(crate) decay_factor: f64,
}

/// The e1RM basis for one candidate: a measured override in
/// force wins; otherwise the supplied selector over usable
/// working sets in the window. Unknown stays unknown.
#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
pub(crate) fn derive_basis(
    out: &ResolverInput,
    session_date: Date,
    exercise_id: &str,
) -> BasisFacts {
    let history = &out.history;
    let session = out.session.date.as_str();
    let override_row = history
        .overrides
        .iter()
        .filter(|row| {
            row.exercise_id == exercise_id
                && row.effective_from.as_str() <= session
                && row
                    .expires_on
                    .as_deref()
                    .is_none_or(|expires| expires >= session)
        })
        .max_by(|a, b| {
            (a.effective_from.as_str(), a.override_id)
                .cmp(&(b.effective_from.as_str(), b.override_id))
        });
    if let Some(row) = override_row {
        let withdrawal = history
            .withdrawals
            .iter()
            .filter(|item| {
                item.exercise_id == exercise_id && item.effective_from.as_str() <= session
            })
            .max_by(|a, b| {
                (a.effective_from.as_str(), a.withdrawal_id)
                    .cmp(&(b.effective_from.as_str(), b.withdrawal_id))
            });
        let withdrawn = withdrawal.is_some_and(|item| {
            (item.effective_from.as_str(), item.created_at.as_str())
                >= (row.effective_from.as_str(), row.created_at.as_str())
        });
        if !withdrawn {
            let effective = Date::parse_prefix(&row.effective_from).unwrap_or(session_date);
            let age = session_date.days_between(effective);
            #[allow(clippy::cast_precision_loss)]
            let decay = decay_factor(out, session_date, age as f64);
            return BasisFacts {
                basis: Some(E1rmBasis {
                    kg: row.e1rm_kg * decay,
                    quality: E1rmQuality::Ok,
                    age_days: Some(age),
                    selector: E1rmSelector::Override,
                    reference: format!("e1rm_override:{}", row.override_id),
                    source_sets: None,
                    decay_factor: if decay < 1.0 { decay } else { 1.0 },
                    above_typical: above_typical(
                        out,
                        session_date,
                        exercise_id,
                        row.e1rm_kg * decay,
                    ),
                }),
                decay_factor: if decay < 1.0 { decay } else { 1.0 },
            };
        }
    }

    let policy = &history.e1rm_policy;
    let cutoff = session_date.add_days(-i64::from(policy.window_days));
    #[allow(clippy::items_after_statements)]
    struct Usable<'a> {
        set: &'a HistorySet,
        date: Date,
        e1rm: f64,
        quality: E1rmQuality,
        decay: f64,
        effective: f64,
    }
    let mut usable: Vec<Usable<'_>> = Vec::new();
    for set in &history.e1rm_sets {
        if !set.is_working_set || !in_equivalents(history, exercise_id, &set.exercise_id) {
            continue;
        }
        let Some(date) = Date::parse_prefix(&set.date) else {
            continue;
        };
        if date < cutoff || date > session_date {
            continue;
        }
        let Some((e1rm, quality)) = set_e1rm(
            set,
            applicable(history, &set.exercise_id),
            &history.e1rm_policy,
        ) else {
            continue;
        };
        #[allow(clippy::cast_precision_loss)]
        let decay = decay_factor(out, session_date, session_date.days_between(date) as f64);
        usable.push(Usable {
            set,
            date,
            e1rm,
            quality,
            decay,
            effective: e1rm * decay,
        });
    }
    if usable.is_empty() {
        return BasisFacts {
            basis: None,
            decay_factor: 1.0,
        };
    }
    #[allow(clippy::items_after_statements)]
    fn latest<'a, 'b>(rows: &[&'a Usable<'b>]) -> Option<&'a Usable<'b>> {
        rows.iter()
            .max_by(|a, b| (a.date, a.set.set_id).cmp(&(b.date, b.set.set_id)))
            .copied()
    }
    let (kg, quality, age_days, decay, decayed, record, source_sets) = match policy.source {
        E1rmSelector::Median => {
            let robust_start = session_date.add_days(-i64::from(policy.robust_window_days));
            let pool: Vec<&Usable<'_>> = usable
                .iter()
                .filter(|row| row.date >= robust_start)
                .collect();
            let pool: Vec<&Usable<'_>> = if pool.is_empty() {
                usable.iter().collect()
            } else {
                pool
            };
            let raw = median(&pool.iter().map(|row| row.e1rm).collect::<Vec<_>>()).unwrap_or(0.0);
            let effective =
                median(&pool.iter().map(|row| row.effective).collect::<Vec<_>>()).unwrap_or(0.0);
            let decay = if raw > 0.0 { effective / raw } else { 1.0 };
            let quality = if pool.iter().any(|row| row.quality == E1rmQuality::Degraded) {
                E1rmQuality::Degraded
            } else {
                E1rmQuality::Ok
            };
            let last = latest(&pool).expect("usable is non-empty");
            let age = Some(session_date.days_between(last.date));
            (
                effective,
                quality,
                age,
                decay,
                decay < 1.0 - 1e-9,
                last.set,
                pool.len(),
            )
        }
        E1rmSelector::MostRecent => {
            let rows: Vec<&Usable<'_>> = usable.iter().collect();
            let row = latest(&rows).expect("usable is non-empty");
            (
                row.effective,
                row.quality,
                Some(session_date.days_between(row.date)),
                row.decay,
                row.decay < 1.0,
                row.set,
                usable.len(),
            )
        }
        // BestUsable (Override was rejected in validation): the
        // highest age-decayed estimate; ties prefer the more
        // recent set, then the later record.
        _ => {
            let row = usable
                .iter()
                .max_by(|a, b| {
                    a.effective
                        .total_cmp(&b.effective)
                        .then((a.date, a.set.set_id).cmp(&(b.date, b.set.set_id)))
                })
                .expect("usable is non-empty");
            (
                row.effective,
                row.quality,
                Some(session_date.days_between(row.date)),
                row.decay,
                row.decay < 1.0,
                row.set,
                usable.len(),
            )
        }
    };
    let decay_factor = if decayed { decay } else { 1.0 };
    BasisFacts {
        basis: Some(E1rmBasis {
            kg,
            quality,
            age_days,
            selector: policy.source,
            reference: set_reference(record),
            source_sets: Some(u32::try_from(source_sets).unwrap_or(u32::MAX)),
            decay_factor,
            above_typical: above_typical(out, session_date, exercise_id, kg),
        }),
        decay_factor,
    }
}

fn set_reference(set: &HistorySet) -> String {
    format!("set:{}/{}", set.session_id, set.set_id)
}

/// The recent typical estimate (median working-set e1RM, decayed like the
/// basis it judges) when `kg` is further above it than the policy allows.
fn above_typical(
    out: &ResolverInput,
    session_date: Date,
    exercise_id: &str,
    kg: f64,
) -> Option<AboveTypical> {
    let history = &out.history;
    let policy = &history.e1rm_policy.plausibility;
    if !policy.enabled {
        return None;
    }
    let cutoff = session_date.add_days(-i64::from(policy.reference_days));
    let mut effective = Vec::new();
    for set in &history.e1rm_sets {
        if !set.is_working_set || !in_equivalents(history, exercise_id, &set.exercise_id) {
            continue;
        }
        let Some(date) = Date::parse_prefix(&set.date).filter(|date| *date >= cutoff) else {
            continue;
        };
        let Some((e1rm, _)) = set_e1rm(
            set,
            applicable(history, &set.exercise_id),
            &history.e1rm_policy,
        ) else {
            continue;
        };
        #[allow(clippy::cast_precision_loss)]
        let age = session_date.days_between(date) as f64;
        effective.push(e1rm * decay_factor(out, session_date, age));
    }
    let sets = u32::try_from(effective.len()).unwrap_or(u32::MAX);
    if sets < policy.min_sets {
        return None;
    }
    let typical = median(&effective).filter(|typical| *typical > 0.0)?;
    (kg / typical - 1.0 > policy.max_above_reference).then_some(AboveTypical {
        typical_kg: typical,
        sets,
    })
}

pub(crate) struct LoadEvidence {
    pub(crate) prior_load_kg: Option<f64>,
    pub(crate) evidence_ref: Option<String>,
    pub(crate) decision: ProgressionDecision,
}

/// Prior-load evidence and the PRG-DP-001 decision for one
/// candidate, from its load-history rows (equivalents included).
pub(crate) fn derive_evidence(
    out: &ResolverInput,
    session_date: Date,
    exercise_id: &str,
) -> LoadEvidence {
    let history = &out.history;
    let mut rows: Vec<&HistorySet> = history
        .load_sets
        .iter()
        .filter(|set| {
            in_equivalents(history, exercise_id, &set.exercise_id)
                && Date::parse_prefix(&set.date).is_some_and(|date| date <= session_date)
        })
        .collect();
    rows.sort_by(|a, b| (a.date.as_str(), a.set_id).cmp(&(b.date.as_str(), b.set_id)));
    let latest = rows
        .iter()
        .filter(|set| set.is_working_set && set.load_kg.is_some())
        .max_by(|a, b| (a.date.as_str(), a.set_id).cmp(&(b.date.as_str(), b.set_id)));
    let (prior_load_kg, evidence_ref) = match latest {
        Some(set) => (set.load_kg, Some(set_reference(set))),
        None => (None, None),
    };
    let policy = &history.progression_policy;
    let mut decision = ProgressionDecision::HoldLoad;
    let rep_top = policy
        .rep_range_top_by_exercise
        .get(exercise_id)
        .copied()
        .flatten();
    if policy
        .scoped_exercise_ids
        .iter()
        .any(|id| id == exercise_id)
        && rep_top.is_some()
        && !rows.is_empty()
    {
        let mut session_order: Vec<&str> = Vec::new();
        for row in &rows {
            if !session_order.contains(&row.session_id.as_str()) {
                session_order.push(row.session_id.as_str());
            }
        }
        let window = usize::try_from(policy.window_sessions).unwrap_or(usize::MAX);
        let recent: BTreeSet<&str> = session_order
            .iter()
            .skip(session_order.len().saturating_sub(window))
            .copied()
            .collect();
        let comparable: Vec<&&HistorySet> = rows
            .iter()
            .filter(|set| {
                recent.contains(set.session_id.as_str())
                    && set.is_working_set
                    && set.reps.is_some()
                    && set.rir.is_some()
                    && !set.flags.contains(&SetFlag::RepsTypo)
            })
            .collect();
        #[allow(clippy::cast_precision_loss)]
        if !comparable.is_empty()
            && comparable.iter().all(|set| {
                set.reps.unwrap_or(0.0) >= f64::from(rep_top.unwrap_or(0))
                    && set.rir.unwrap_or(f64::MIN) >= policy.min_rir_at_top as f64
            })
        {
            decision = ProgressionDecision::AddIncrement;
        }
    }
    LoadEvidence {
        prior_load_kg,
        evidence_ref,
        decision,
    }
}

/// The typed load fact for one candidate in one slot, judged
/// from the slot shape, candidate facts, derived basis and
/// load evidence. A slot that does not allow top-set structure
/// is the amendment shape: a forced pick holds its prior load
/// and never progresses a substitution just chosen.
#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
pub(crate) fn derive_load_fact(
    slot: &SlotInput,
    candidate: &Candidate,
    evidence: &LoadEvidence,
) -> LoadFact {
    let prior = evidence.prior_load_kg;
    let evidence_ref = if prior.is_some() {
        evidence.evidence_ref.clone()
    } else {
        None
    };
    let increment = crate::loads::fact_increment(candidate);
    let fact = |kind: LoadFactKind,
                base: Option<f64>,
                decision: Option<ProgressionDecision>,
                unknown_reason: Option<LoadUnknownReason>,
                with_prior: bool| LoadFact {
        kind,
        base_load_kg: base,
        prior_load_kg: if with_prior { prior } else { None },
        decision,
        evidence_ref: if with_prior {
            evidence_ref.clone()
        } else {
            None
        },
        unknown_reason,
    };
    if slot.scheme.power {
        return if candidate.bodyweight {
            fact(LoadFactKind::PowerQuality, Some(0.0), None, None, true)
        } else {
            fact(
                LoadFactKind::PowerQuality,
                None,
                None,
                Some(LoadUnknownReason::PowerQualityStopNoLoadTarget),
                true,
            )
        };
    }
    if candidate.time_based {
        return if candidate.bodyweight {
            fact(LoadFactKind::TimeBased, Some(0.0), None, None, true)
        } else if let Some(prior) = prior {
            fact(
                LoadFactKind::TimeBased,
                Some(round_down(prior, increment)),
                None,
                None,
                true,
            )
        } else {
            fact(
                LoadFactKind::TimeBased,
                None,
                None,
                Some(LoadUnknownReason::NoWorkingHistory),
                true,
            )
        };
    }
    match slot.scheme.load_source {
        LoadSource::Bodyweight => {
            if candidate.bodyweight {
                fact(LoadFactKind::Bodyweight, Some(0.0), None, None, true)
            } else {
                fact(
                    LoadFactKind::Unknown,
                    None,
                    None,
                    Some(LoadUnknownReason::BodyweightSourceMismatch),
                    false,
                )
            }
        }
        LoadSource::E1rm => {
            if candidate.loadable && candidate.e1rm_basis.is_some() {
                fact(LoadFactKind::E1rm, None, None, None, false)
            } else if !candidate.loadable {
                if candidate.bodyweight {
                    fact(LoadFactKind::Bodyweight, Some(0.0), None, None, true)
                } else if let Some(prior) = prior {
                    fact(
                        LoadFactKind::NotLoadable,
                        Some(round_down(prior, increment)),
                        None,
                        None,
                        true,
                    )
                } else {
                    fact(
                        LoadFactKind::NotLoadable,
                        None,
                        None,
                        Some(LoadUnknownReason::NoWorkingHistory),
                        true,
                    )
                }
            } else if let Some(prior) = prior {
                fact(
                    LoadFactKind::LatestLoad,
                    Some(round_down(prior, increment)),
                    None,
                    None,
                    true,
                )
            } else {
                fact(
                    LoadFactKind::Unknown,
                    None,
                    None,
                    Some(LoadUnknownReason::NoE1rmBasis),
                    false,
                )
            }
        }
        LoadSource::DoubleProgression => {
            if !candidate.loadable && !candidate.bodyweight {
                return if let Some(prior) = prior {
                    fact(
                        LoadFactKind::NotLoadable,
                        Some(round_down(prior, increment)),
                        None,
                        None,
                        true,
                    )
                } else {
                    fact(
                        LoadFactKind::NotLoadable,
                        None,
                        None,
                        Some(LoadUnknownReason::NoWorkingHistory),
                        true,
                    )
                };
            }
            let decision = if slot.allow_top_set {
                evidence.decision
            } else {
                ProgressionDecision::HoldLoad
            };
            match prior {
                None if candidate.bodyweight => fact(
                    LoadFactKind::DoubleProgression,
                    Some(0.0),
                    Some(decision),
                    None,
                    true,
                ),
                None => fact(
                    LoadFactKind::DoubleProgression,
                    None,
                    Some(decision),
                    Some(LoadUnknownReason::NoWorkingHistory),
                    true,
                ),
                Some(prior) if candidate.bodyweight && prior == 0.0 => fact(
                    LoadFactKind::DoubleProgression,
                    Some(0.0),
                    Some(decision),
                    None,
                    true,
                ),
                Some(prior) => {
                    let raw = if decision == ProgressionDecision::AddIncrement {
                        prior + increment
                    } else {
                        prior
                    };
                    fact(
                        LoadFactKind::DoubleProgression,
                        Some(round_down(raw, increment)),
                        Some(decision),
                        None,
                        true,
                    )
                }
            }
        }
    }
}

/// One calibration frame after the fit filters: rows that may
/// calibrate a velocity median, with family and e1RM resolved.
pub(crate) struct VbtRow<'a> {
    pub(crate) set: &'a HistorySet,
    pub(crate) family: &'a str,
    pub(crate) reps: i64,
}

pub(crate) fn vbt_frame<'a, H: VbtHistory + ?Sized>(
    history: &'a H,
    rows: &[&'a HistorySet],
) -> Vec<VbtRow<'a>> {
    let policy = history.vbt_policy();
    let mut frame: Vec<VbtRow<'a>> = Vec::new();
    for set in rows {
        let Some(Some(family)) = history
            .vbt_policy()
            .family_by_exercise
            .get(&set.exercise_id)
        else {
            continue;
        };
        if !set.is_working_set
            || set.velocity_mps.is_none_or(|velocity| velocity <= 0.0)
            || !rir_within(set.rir, policy.fit_rir_low, policy.fit_rir_high)
            || set.load_basis.as_deref() == Some("unknown")
            || set.flags.contains(&SetFlag::RepsTypo)
        {
            continue;
        }
        let Some(reps) = set.reps else { continue };
        #[allow(clippy::cast_precision_loss)]
        if reps < f64::from(policy.reps_min) || reps > f64::from(policy.reps_max) {
            continue;
        }
        #[allow(clippy::cast_possible_truncation)]
        frame.push(VbtRow {
            set,
            family,
            reps: reps as i64,
        });
    }
    // Warm-up-range loads carry no useful velocity information:
    // drop sets whose e1RM is below the supplied fraction of
    // the lift's best in frame. Sets with no e1RM stay: unknown
    // is not too light.
    let mut best: BTreeMap<&str, f64> = BTreeMap::new();
    for row in &frame {
        if let Some((e1rm, _)) = set_e1rm(
            row.set,
            applicable(history, &row.set.exercise_id),
            history.e1rm_policy(),
        ) {
            let entry = best.entry(row.set.exercise_id.as_str()).or_insert(e1rm);
            if e1rm > *entry {
                *entry = e1rm;
            }
        }
    }
    frame.retain(|row| {
        match (
            set_e1rm(
                row.set,
                applicable(history, &row.set.exercise_id),
                history.e1rm_policy(),
            ),
            best.get(row.set.exercise_id.as_str()),
        ) {
            (Some((e1rm, _)), Some(best)) => e1rm >= best * policy.min_load_fraction,
            _ => true,
        }
    });
    // Iterative velocity-outlier rejection per (lift, reps)
    // group under the supplied width/floor/pass policy.
    for _ in 0..policy.outlier_passes {
        let mut groups: BTreeMap<(&str, i64), Vec<f64>> = BTreeMap::new();
        for row in &frame {
            groups
                .entry((row.set.exercise_id.as_str(), row.reps))
                .or_default()
                .push(row.set.velocity_mps.unwrap_or(0.0));
        }
        let mut centres: BTreeMap<(&str, i64), (f64, f64)> = BTreeMap::new();
        for (key, velocities) in &groups {
            if velocities.len() < usize::try_from(policy.outlier_min_group).unwrap_or(usize::MAX) {
                continue;
            }
            let Some(centre) = median(velocities) else {
                continue;
            };
            let spread = mad(velocities).unwrap_or(0.0);
            if spread > 0.0 {
                centres.insert(*key, (centre, spread));
            }
        }
        let before = frame.len();
        frame.retain(
            |row| match centres.get(&(row.set.exercise_id.as_str(), row.reps)) {
                Some((centre, spread)) => {
                    (row.set.velocity_mps.unwrap_or(0.0) - centre).abs()
                        <= policy.outlier_k * spread
                }
                None => true,
            },
        );
        if frame.len() == before {
            break;
        }
    }
    frame
}

/// Solve a small dense linear system by Gaussian elimination
/// with partial pivoting; `None` when singular. The pooled
/// fit's design matrix is the only caller.
pub(crate) fn solve_linear(mut matrix: Vec<Vec<f64>>, mut rhs: Vec<f64>) -> Option<Vec<f64>> {
    let n = rhs.len();
    for column in 0..n {
        let pivot = (column..n).max_by(|a, b| {
            matrix[*a][column]
                .abs()
                .total_cmp(&matrix[*b][column].abs())
        })?;
        if matrix[pivot][column].abs() < 1e-12 {
            return None;
        }
        matrix.swap(column, pivot);
        rhs.swap(column, pivot);
        let divisor = matrix[column][column];
        for row in 0..n {
            if row == column {
                continue;
            }
            let factor = matrix[row][column] / divisor;
            if factor == 0.0 {
                continue;
            }
            for entry in column..n {
                matrix[row][entry] -= factor * matrix[column][entry];
            }
            rhs[row] -= factor * rhs[column];
        }
    }
    Some(
        (0..n)
            .map(|index| rhs[index] / matrix[index][index])
            .collect(),
    )
}

pub(crate) struct PooledFit {
    pub(crate) slope: f64,
    pub(crate) intercept: f64,
    pub(crate) rep_coef: f64,
    pub(crate) rir_coef: Option<f64>,
    pub(crate) reference_load: f64,
    pub(crate) residual_mad: f64,
    pub(crate) r2: Option<f64>,
    pub(crate) load_min: f64,
    pub(crate) load_max: f64,
    pub(crate) reps_min: i64,
    pub(crate) reps_max: i64,
    pub(crate) n_sets: u32,
    pub(crate) n_sessions: u32,
    pub(crate) window_start: String,
}

/// Two-stage pooled load-velocity fit across one lift's rep
/// counts: a shared load/RIR slope with a categorical intercept
/// per rep count, then a weighted line through those intercepts
/// against rep number. A single raw regression lets the
/// load/reps correlation flip the rep term's sign; the
/// two-stage form keeps the load slope identified within rep
/// counts. Refused rather than issued when a trend is
/// non-negative or a gate fails.
#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
pub(crate) fn pooled_fit<H: VbtHistory + ?Sized>(
    history: &H,
    rows: &[&VbtRow<'_>],
) -> Option<PooledFit> {
    let policy = history.vbt_policy();
    let mut counts: BTreeMap<i64, usize> = BTreeMap::new();
    for row in rows {
        *counts.entry(row.reps).or_insert(0) += 1;
    }
    let kept: Vec<i64> = counts
        .iter()
        .filter(|(_, count)| {
            **count >= usize::try_from(policy.pooled_min_sets_per_rep).unwrap_or(usize::MAX)
        })
        .map(|(reps, _)| *reps)
        .collect();
    if kept.len() < usize::try_from(policy.min_distinct_reps.max(2)).unwrap_or(usize::MAX) {
        return None;
    }
    let frame: Vec<&VbtRow<'_>> = rows
        .iter()
        .filter(|row| kept.contains(&row.reps))
        .copied()
        .collect();
    if frame.len() < usize::try_from(policy.min_sets_lift).unwrap_or(usize::MAX) {
        return None;
    }
    let loads: Vec<f64> = frame.iter().filter_map(|row| row.set.load_kg).collect();
    if loads.len() != frame.len() {
        return None;
    }
    let distinct_loads: BTreeSet<u64> = loads.iter().map(|load| load.to_bits()).collect();
    if distinct_loads.len() < usize::try_from(policy.min_distinct_loads).unwrap_or(usize::MAX) {
        return None;
    }
    let top = loads.iter().copied().fold(f64::MIN, f64::max);
    let bottom = loads.iter().copied().fold(f64::MAX, f64::min);
    if top <= 0.0 || (top - bottom) / top < policy.min_load_span {
        return None;
    }
    let rirs: Vec<f64> = frame.iter().map(|row| row.set.rir.unwrap_or(0.0)).collect();
    let has_rir = rirs.iter().any(|rir| rir.total_cmp(&rirs[0]).is_ne());
    // Design: intercept, load, optional RIR, rep dummies.
    let width = 2 + usize::from(has_rir) + (kept.len() - 1);
    let mut normal = vec![vec![0.0; width]; width];
    let mut rhs = vec![0.0; width];
    for (index, row) in frame.iter().enumerate() {
        #[allow(clippy::cast_precision_loss)]
        let mut design = vec![1.0, loads[index]];
        if has_rir {
            design.push(rirs[index]);
        }
        for reps in &kept[1..] {
            design.push(if row.reps == *reps { 1.0 } else { 0.0 });
        }
        let velocity = row.set.velocity_mps.unwrap_or(0.0);
        for i in 0..width {
            rhs[i] += design[i] * velocity;
            for j in 0..width {
                normal[i][j] += design[i] * design[j];
            }
        }
    }
    let beta = solve_linear(normal, rhs)?;
    let slope = beta[1];
    if !slope.is_finite() || slope >= 0.0 {
        return None;
    }
    let mut index = 2;
    let rir_coef = if has_rir {
        let value = beta[index];
        index += 1;
        Some(value)
    } else {
        None
    };
    let mut per_rep: Vec<(f64, f64)> = Vec::new();
    #[allow(clippy::cast_precision_loss)]
    per_rep.push((kept[0] as f64, beta[0]));
    for (offset, reps) in kept[1..].iter().enumerate() {
        #[allow(clippy::cast_precision_loss)]
        per_rep.push((*reps as f64, beta[0] + beta[index + offset]));
    }
    #[allow(clippy::cast_precision_loss)]
    let weights: Vec<f64> = kept.iter().map(|reps| counts[reps] as f64).collect();
    let total_weight: f64 = weights.iter().sum();
    let x_bar: f64 = per_rep
        .iter()
        .zip(&weights)
        .map(|((x, _), w)| x * w)
        .sum::<f64>()
        / total_weight;
    let y_bar: f64 = per_rep
        .iter()
        .zip(&weights)
        .map(|((_, y), w)| y * w)
        .sum::<f64>()
        / total_weight;
    let denominator: f64 = per_rep
        .iter()
        .zip(&weights)
        .map(|((x, _), w)| w * (x - x_bar) * (x - x_bar))
        .sum();
    if denominator <= 0.0 {
        return None;
    }
    let rep_coef: f64 = per_rep
        .iter()
        .zip(&weights)
        .map(|((x, y), w)| w * (x - x_bar) * (y - y_bar))
        .sum::<f64>()
        / denominator;
    if !rep_coef.is_finite() || rep_coef >= 0.0 {
        return None;
    }
    let intercept = y_bar - rep_coef * x_bar;
    // Residual spread must be finite for the fit to state a
    // target at all.
    let residuals: Vec<f64> = frame
        .iter()
        .enumerate()
        .map(|(index, row)| {
            #[allow(clippy::cast_precision_loss)]
            let predicted = intercept
                + rep_coef * row.reps as f64
                + slope * loads[index]
                + rir_coef.unwrap_or(0.0) * rirs[index];
            row.set.velocity_mps.unwrap_or(0.0) - predicted
        })
        .collect();
    let residual_mad = mad(&residuals)?;
    if !residual_mad.is_finite() {
        return None;
    }
    let total = residuals
        .iter()
        .map(|residual| residual * residual)
        .sum::<f64>();
    let values: Vec<f64> = frame
        .iter()
        .map(|row| row.set.velocity_mps.unwrap_or(0.0))
        .collect();
    #[allow(clippy::cast_precision_loss)]
    let mean = values.iter().sum::<f64>() / values.len() as f64;
    let total_variance = values
        .iter()
        .map(|value| (value - mean) * (value - mean))
        .sum::<f64>();
    let r2 = if total_variance > 0.0 {
        let value = 1.0 - total / total_variance;
        if value.is_finite() {
            Some(value)
        } else {
            None
        }
    } else {
        None
    };
    let dates: BTreeSet<&str> = frame.iter().map(|row| row.set.date.as_str()).collect();
    Some(PooledFit {
        slope,
        intercept,
        rep_coef,
        rir_coef,
        reference_load: median(&loads)?,
        residual_mad,
        r2,
        load_min: bottom,
        load_max: top,
        reps_min: *kept.first()?,
        reps_max: *kept.last()?,
        n_sets: u32::try_from(frame.len()).unwrap_or(u32::MAX),
        n_sessions: u32::try_from(dates.len()).unwrap_or(u32::MAX),
        window_start: dates.iter().next()?.to_string(),
    })
}

struct LiftFacts {
    components: BTreeMap<String, f64>,
    n_sets: u32,
    last_date: Option<String>,
}

fn ratio_score(ratio: f64, tolerance: f64) -> f64 {
    clamp01(0.5 + (ratio - 1.0) / (2.0 * tolerance))
}

/// Per-lift performance components from the last working
/// session: e1RM trend against the prior baseline, mean RIR,
/// and velocity against the calibration median. Absent
/// components stay absent, never assumed favourable.
fn derive_lift(
    out: &ResolverInput,
    session_date: Date,
    exercise_id: &str,
    vbt: &VbtCalibration,
) -> LiftFacts {
    let neutral = LiftFacts {
        components: BTreeMap::new(),
        n_sets: 0,
        last_date: None,
    };
    if !out.history.lift_policy.enabled {
        return neutral;
    }
    let history = &out.history;
    let rows: Vec<&HistorySet> = history
        .lift_sets
        .iter()
        .filter(|set| {
            set.is_working_set
                && in_equivalents(history, exercise_id, &set.exercise_id)
                && Date::parse_prefix(&set.date).is_some_and(|date| date <= session_date)
        })
        .collect();
    let Some(last_date) = rows.iter().map(|set| set.date.as_str()).max() else {
        return neutral;
    };
    let last: Vec<&HistorySet> = rows
        .iter()
        .filter(|set| set.date == last_date)
        .copied()
        .collect();
    let settings = &out.settings.load_adjustment;
    let mut components: BTreeMap<String, f64> = BTreeMap::new();
    let e1rm_of = |set: &HistorySet| {
        set_e1rm(
            set,
            applicable(history, &set.exercise_id),
            &history.e1rm_policy,
        )
        .map(|(kg, _)| kg)
    };
    if let Some(latest) = last.iter().filter_map(|set| e1rm_of(set)).reduce(f64::max) {
        let last_day = Date::parse_prefix(last_date).unwrap_or(session_date);
        let prior_start = last_day.add_days(-i64::from(settings.lift_prior_window_days));
        let prior: Vec<f64> = rows
            .iter()
            .filter(|set| {
                Date::parse_prefix(&set.date)
                    .is_some_and(|date| date < last_day && date >= prior_start)
            })
            .filter_map(|set| e1rm_of(set))
            .collect();
        if let Some(baseline) = median(&prior) {
            if baseline > 0.0 {
                components.insert(
                    "e1rm".to_string(),
                    ratio_score(latest / baseline, settings.lift_e1rm_tolerance),
                );
            }
        }
    }
    let rirs: Vec<f64> = last.iter().filter_map(|set| set.rir).collect();
    if !rirs.is_empty() {
        #[allow(clippy::cast_precision_loss)]
        let mean = rirs.iter().sum::<f64>() / rirs.len() as f64;
        components.insert(
            "rir".to_string(),
            clamp01(0.5 + (mean - settings.lift_rir_reference) / 5.0),
        );
    }
    let ratios: Vec<f64> = last
        .iter()
        .filter_map(|set| {
            let velocity = set.velocity_mps.filter(|velocity| *velocity > 0.0)?;
            #[allow(clippy::cast_possible_truncation)]
            let reps = set.reps? as i64;
            let target = vbt.lookup(exercise_id, reps)?;
            if target == 0.0 {
                None
            } else {
                Some(velocity / target)
            }
        })
        .collect();
    if !ratios.is_empty() {
        #[allow(clippy::cast_precision_loss)]
        let mean = ratios.iter().sum::<f64>() / ratios.len() as f64;
        components.insert(
            "vbt".to_string(),
            ratio_score(mean, settings.lift_velocity_tolerance),
        );
    }
    LiftFacts {
        components,
        n_sets: u32::try_from(last.len()).unwrap_or(u32::MAX),
        last_date: Some(last_date.to_string()),
    }
}

/// `SplitMix64`: the stated bootstrap generator, seeded from the
/// supplied policy so the fit is reproducible from the document
/// alone. Index selection is modulo the band size; the slight
/// modulo bias is immaterial at bootstrap sample sizes and is
/// part of the stated method.
struct SplitMix64 {
    state: u64,
}

impl SplitMix64 {
    fn next_index(&mut self, n: usize) -> usize {
        self.state = self.state.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.state;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        let value = z ^ (z >> 31);
        usize::try_from(value % u64::try_from(n).unwrap_or(1)).unwrap_or(0)
    }
}

fn quantile(ordered: &[f64], q: f64) -> f64 {
    if ordered.len() == 1 {
        return ordered[0];
    }
    #[allow(clippy::cast_precision_loss)]
    let pos = q * (ordered.len() - 1) as f64;
    #[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
    let low = pos as usize;
    let frac = pos - f64::from(u32::try_from(low).unwrap_or(u32::MAX));
    if low + 1 >= ordered.len() {
        return ordered[ordered.len() - 1];
    }
    ordered[low] + frac * (ordered[low + 1] - ordered[low])
}

/// Continuity calibration fit from completed returns: per lift,
/// the first session after a gap against the last pre-gap
/// session (best working e1RM each day), banded by gap, with a
/// bootstrap interval and the supplied gates. An under-powered
/// band keeps the fixed multiplier with its reason stated.
/// The raw fields of one set the continuity fit reads.
pub(crate) struct ContinuitySet<'a> {
    pub exercise_id: &'a str,
    pub date: &'a str,
    pub load_kg: Option<f64>,
    pub reps: Option<f64>,
    pub rir: Option<f64>,
    pub is_working_set: bool,
}

/// The canonical prescription fit, over the session document.
fn derive_continuity(out: &ResolverInput, session_date: Date) -> ContinuityCalibration {
    let history = &out.history;
    fit_continuity(
        history.continuity_sets.iter().map(|set| ContinuitySet {
            exercise_id: &set.exercise_id,
            date: &set.date,
            load_kg: set.load_kg,
            reps: set.reps,
            rir: set.rir,
            is_working_set: set.is_working_set,
        }),
        |exercise_id| applicable(history, exercise_id),
        history.e1rm_policy.max_usable_reps,
        &ContinuityTiers::from(&out.settings.modifiers),
        &history.continuity_policy,
        HistoryCutoff::ThroughDate(session_date),
    )
}

#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
pub(crate) fn fit_continuity<'a>(
    sets: impl Iterator<Item = ContinuitySet<'a>>,
    e1rm_applicable: impl Fn(&str) -> bool,
    max_usable_reps: u32,
    tiers: &ContinuityTiers,
    policy: &ContinuityPolicy,
    cutoff: HistoryCutoff,
) -> ContinuityCalibration {
    // Best working e1RM per (exercise, day).
    let mut days: BTreeMap<&str, BTreeMap<Date, f64>> = BTreeMap::new();
    for set in sets {
        if !set.is_working_set {
            continue;
        }
        let Some(date) = Date::parse_prefix(set.date) else {
            continue;
        };
        if !cutoff.includes(date) {
            continue;
        }
        let Some(e1rm) = set_e1rm_kg(
            set.load_kg,
            set.reps,
            set.rir,
            e1rm_applicable(set.exercise_id),
            max_usable_reps,
        ) else {
            continue;
        };
        let entry = days
            .entry(set.exercise_id)
            .or_default()
            .entry(date)
            .or_insert(e1rm);
        if e1rm > *entry {
            *entry = e1rm;
        }
    }
    let mut returns: [Vec<f64>; 3] = [Vec::new(), Vec::new(), Vec::new()];
    for sessions in days.values() {
        let rows: Vec<(Date, f64)> = sessions.iter().map(|(date, e1rm)| (*date, *e1rm)).collect();
        for pair in rows.windows(2) {
            let (previous_date, before) = pair[0];
            let (current_date, after) = pair[1];
            let gap = current_date.days_between(previous_date);
            if gap < i64::from(tiers.short_gap_days)
                || gap > i64::from(policy.max_gap_days)
                || before <= 0.0
            {
                continue;
            }
            let band = match gap {
                gap if gap >= i64::from(tiers.long_gap_days) => 2,
                gap if gap >= i64::from(tiers.medium_gap_days) => 1,
                _ => 0,
            };
            let ratio = after / before;
            if ratio >= policy.min_ratio && ratio <= policy.max_ratio {
                returns[band].push(ratio);
            }
        }
    }
    let n_total: u32 = returns
        .iter()
        .map(|values| u32::try_from(values.len()).unwrap_or(u32::MAX))
        .sum();
    #[allow(clippy::cast_sign_loss)]
    let mut rng = SplitMix64 {
        state: policy.seed as u64,
    };
    let fixed = [1.0, tiers.medium_multiplier, tiers.long_multiplier];
    let mut bands: Vec<ContinuityBandEstimate> = Vec::new();
    for (band, values) in returns.iter().enumerate() {
        let n = values.len();
        let median_value = median(values);
        let (low, high) = if n > 0 && policy.bootstrap_samples > 0 {
            let mut estimates: Vec<f64> = (0..policy.bootstrap_samples)
                .map(|_| {
                    let draw: Vec<f64> = (0..n).map(|_| values[rng.next_index(n)]).collect();
                    median(&draw).unwrap_or(0.0)
                })
                .collect();
            estimates.sort_by(f64::total_cmp);
            let alpha = (1.0 - policy.confidence) / 2.0;
            (
                Some(quantile(&estimates, alpha)),
                Some(quantile(&estimates, 1.0 - alpha)),
            )
        } else {
            (None, None)
        };
        let n_u32 = u32::try_from(n).unwrap_or(u32::MAX);
        let (status, mut reason) =
            if n_u32 < policy.min_returns_per_band || n_total < policy.min_total_returns {
                (
                    ContinuityBandStatus::Insufficient,
                    format!(
                        "{n} return(s) in this band, {n_total} total; need {}/{}; fixed rule kept",
                        policy.min_returns_per_band, policy.min_total_returns
                    ),
                )
            } else if match (low, high) {
                (Some(low), Some(high)) => high - low > policy.max_ci_width,
                _ => true,
            } {
                (
                    ContinuityBandStatus::Uncertain,
                    "bootstrap interval is too wide; fixed rule kept".to_string(),
                )
            } else if !policy.enabled {
                (
                    ContinuityBandStatus::Disabled,
                    "calibration disabled; fixed rule kept".to_string(),
                )
            } else if !policy.apply {
                (
                    ContinuityBandStatus::ReportOnly,
                    "calibration report only; fixed rule kept".to_string(),
                )
            } else {
                (ContinuityBandStatus::Applied, String::new())
            };
        // The gated-ok path splits into applied / relax-blocked /
        // equals-fixed; every other status keeps fixed and
        // carries no factor.
        let (status, factor) = if status == ContinuityBandStatus::Applied {
            let median_value = median_value.unwrap_or(fixed[band]);
            let candidate = if policy.allow_relax_fixed {
                median_value
            } else {
                median_value.min(fixed[band])
            };
            let factor = candidate.clamp(policy.factor_floor, 1.0);
            if !policy.allow_relax_fixed && median_value > fixed[band] {
                reason = "model suggests less reduction than the fixed rule; fixed rule kept"
                    .to_string();
                (ContinuityBandStatus::RelaxBlocked, None)
            } else if (factor - fixed[band]).abs() < 1e-9 {
                reason = "calibrated factor equals the fixed rule".to_string();
                (ContinuityBandStatus::EqualsFixed, None)
            } else {
                reason = format!(
                    "calibrated from {n} return(s); CI {:.3}-{:.3}",
                    low.unwrap_or(0.0),
                    high.unwrap_or(0.0)
                );
                (ContinuityBandStatus::Applied, Some(round4(factor)))
            }
        } else {
            (status, None)
        };
        bands.push(ContinuityBandEstimate {
            status,
            factor,
            n: n_u32,
            median: median_value,
            ci_low: low,
            ci_high: high,
            reason,
        });
    }
    let mut bands = bands.into_iter();
    ContinuityCalibration {
        bands: ContinuityBands {
            short: bands.next().expect("three bands"),
            medium: bands.next().expect("three bands"),
            long: bands.next().expect("three bands"),
        },
        n_total,
        confidence: policy.confidence,
        enabled: policy.enabled,
        apply: policy.apply,
        min_returns_per_band: policy.min_returns_per_band,
        min_total_returns: policy.min_total_returns,
        max_ci_width: policy.max_ci_width,
        factor_floor: policy.factor_floor,
        allow_relax_fixed: policy.allow_relax_fixed,
    }
}

/// Derive every training-history fact into the prepared
/// document: last-used (the dwell counter is supplied), e1RM basis/decay, load facts,
/// per-lift components and the continuity calibration.
///
/// # Errors
/// [`ResolveError::InvalidInput`] when a raw row or supplied
/// policy value is malformed.
pub fn prepare_history(out: &mut ResolverInput) -> Result<(), ResolveError> {
    let session_date = validate(out)?;
    let VbtDerived {
        out: vbt_out,
        lookup: vbt,
    } = derive_vbt(&out.history, session_date);
    out.modifiers.continuity_calibration = derive_continuity(out, session_date);
    // Per-exercise derivations are slot-independent; the load
    // fact additionally reads the slot shape.
    let mut basis_by_exercise: BTreeMap<String, BasisFacts> = BTreeMap::new();
    let mut evidence_by_exercise: BTreeMap<String, LoadEvidence> = BTreeMap::new();
    let mut lift_by_exercise: BTreeMap<String, LiftFacts> = BTreeMap::new();
    let exercise_ids: BTreeSet<String> = out
        .slots
        .iter()
        .flat_map(|slot| slot.candidates.iter().map(|c| c.exercise_id.clone()))
        .collect();
    for exercise_id in &exercise_ids {
        basis_by_exercise.insert(
            exercise_id.clone(),
            derive_basis(out, session_date, exercise_id),
        );
        evidence_by_exercise.insert(
            exercise_id.clone(),
            derive_evidence(out, session_date, exercise_id),
        );
        lift_by_exercise.insert(
            exercise_id.clone(),
            derive_lift(out, session_date, exercise_id, &vbt),
        );
    }
    for slot in &mut out.slots {
        // The slot shape the load fact judges, cloned so the
        // candidate loop can mutate candidates.
        let slot_shape = SlotInput {
            group_shape: Vec::new(),
            id: slot.id.clone(),
            role: slot.role,
            essential: slot.essential,
            scheme: slot.scheme.clone(),
            permitted_patterns: Vec::new(),
            allow_top_set: slot.allow_top_set,
            flare_override: slot.flare_override,
            dup: None,
            previous_choice: None,
            candidates: Vec::new(),
        };
        for candidate in &mut slot.candidates {
            let days: BTreeSet<&str> = out
                .history
                .candidate_days
                .get(&candidate.exercise_id)
                .map_or_else(BTreeSet::new, |days| {
                    days.iter()
                        .map(String::as_str)
                        .filter(|day| {
                            Date::parse_prefix(day).is_some_and(|date| date < session_date)
                        })
                        .collect()
                });
            candidate.dwell_count = out
                .history
                .dwell_counts
                .get(&candidate.exercise_id)
                .copied()
                .unwrap_or(0);
            candidate.last_choice_date = days.iter().max().map(|day| (*day).to_string());
            if let Some(facts) = basis_by_exercise.get(&candidate.exercise_id) {
                candidate.e1rm_basis = facts.basis.clone();
                candidate.decay_factor = facts.decay_factor;
            }
            if let Some(lift) = lift_by_exercise.get(&candidate.exercise_id) {
                candidate.load_adjustment.lift_components = lift.components.clone();
                candidate.load_adjustment.lift_n_sets = lift.n_sets;
                candidate.load_adjustment.lift_last_date = lift.last_date.clone();
            }
            if let Some(evidence) = evidence_by_exercise.get(&candidate.exercise_id) {
                candidate.load_fact = derive_load_fact(&slot_shape, candidate, evidence);
            }
        }
    }
    out.derived_vbt = Some(vbt_out);
    Ok(())
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{E1rmOverrideRow, E1rmWithdrawalRow, LoadSource};
    use crate::test_support::{history_set, input};

    fn prepared(doc: &ResolverInput) -> ResolverInput {
        let mut out = doc.clone();
        prepare_history(&mut out).expect("history prepares");
        out
    }

    fn candidate<'a>(doc: &'a ResolverInput, exercise_id: &str) -> &'a Candidate {
        doc.slots[0]
            .candidates
            .iter()
            .find(|candidate| candidate.exercise_id == exercise_id)
            .expect("candidate")
    }

    #[test]
    fn supplied_dwell_count_is_used_raw_and_last_used_is_strictly_before() {
        let mut doc = input();
        doc.history.candidate_days.insert(
            "a".to_string(),
            vec![
                "2026-12-01".to_string(),
                "2026-12-08".to_string(),
                "2026-12-15".to_string(),
                "2026-12-22".to_string(),
                "2026-12-29".to_string(),
                "2026-12-30".to_string(),
                "2026-12-31".to_string(),
                "2027-01-04".to_string(),
            ],
        );
        doc.history.dwell_counts.insert("a".to_string(), 8);
        let out = prepared(&doc);
        // The host counter is used raw (not reduced modulo the target);
        // the session day itself never counts for the last-used date.
        assert_eq!(candidate(&out, "a").dwell_count, 8);
        assert_eq!(
            candidate(&out, "a").last_choice_date.as_deref(),
            Some("2026-12-31")
        );
    }

    #[test]
    fn override_basis_wins_until_withdrawn_or_expired() {
        let mut doc = input();
        doc.history.overrides.push(E1rmOverrideRow {
            override_id: 1,
            exercise_id: "a".to_string(),
            e1rm_kg: 140.0,
            effective_from: "2026-12-28".to_string(),
            expires_on: None,
            created_at: "2026-12-28".to_string(),
        });
        let out = prepared(&doc);
        let basis = candidate(&out, "a").e1rm_basis.as_ref().expect("basis");
        assert_eq!(basis.kg, 140.0);
        assert_eq!(basis.selector, E1rmSelector::Override);
        assert_eq!(basis.age_days, Some(7));
        assert_eq!(candidate(&out, "a").load_fact.kind, LoadFactKind::E1rm);

        doc.history.withdrawals.push(E1rmWithdrawalRow {
            withdrawal_id: 1,
            exercise_id: "a".to_string(),
            effective_from: "2027-01-01".to_string(),
            created_at: "2027-01-01".to_string(),
        });
        let out = prepared(&doc);
        assert!(candidate(&out, "a").e1rm_basis.is_none());
        assert_eq!(
            candidate(&out, "a").load_fact.unknown_reason,
            Some(LoadUnknownReason::NoE1rmBasis)
        );
    }

    #[test]
    fn set_basis_selectors_and_decay_suspension() {
        let mut doc = input();
        // 100 kg x 5 @ RIR 2 -> e1RM 123.33 on 2026-11-16
        // (49 days before); 90 kg x 5 @ RIR 2 a week ago.
        doc.history.e1rm_sets = vec![
            history_set(1, "a", "2026-11-16", Some(100.0), Some(5.0), Some(2.0)),
            history_set(2, "a", "2026-12-28", Some(90.0), Some(5.0), Some(2.0)),
        ];
        let out = prepared(&doc);
        let basis = candidate(&out, "a").e1rm_basis.as_ref().expect("basis");
        // Best usable after decay: the older set decayed by
        // 4 weeks past grace (x0.96) still beats the recent one.
        assert!((basis.kg - 123.3333 * 0.96).abs() < 0.01);
        assert!((candidate(&out, "a").decay_factor - 0.96).abs() < 1e-9);

        // A last session 40 days ago suspends decay entirely:
        // continuity owns that absence.
        doc.calendar.last_session_date = Some("2026-11-25".to_string());
        let out = prepared(&doc);
        let basis = candidate(&out, "a").e1rm_basis.as_ref().expect("basis");
        assert!((basis.kg - 123.3333).abs() < 0.01);
        assert_eq!(candidate(&out, "a").decay_factor, 1.0);

        doc.calendar.last_session_date = None;
        doc.history.e1rm_policy.source = E1rmSelector::MostRecent;
        let out = prepared(&doc);
        let basis = candidate(&out, "a").e1rm_basis.as_ref().expect("basis");
        assert!((basis.kg - 111.0).abs() < 0.01);
        assert_eq!(basis.age_days, Some(7));
    }

    #[test]
    fn progression_decision_and_forced_hold() {
        let mut doc = input();
        doc.slots[0].scheme.load_source = LoadSource::DoubleProgression;
        doc.history
            .progression_policy
            .scoped_exercise_ids
            .push("a".to_string());
        doc.history
            .progression_policy
            .rep_range_top_by_exercise
            .insert("a".to_string(), Some(12));
        doc.history.load_sets = vec![
            history_set(1, "a", "2026-12-21", Some(47.5), Some(12.0), Some(2.0)),
            history_set(2, "a", "2026-12-28", Some(47.5), Some(12.0), Some(1.0)),
        ];
        let out = prepared(&doc);
        let fact = &candidate(&out, "a").load_fact;
        assert_eq!(fact.kind, LoadFactKind::DoubleProgression);
        assert_eq!(fact.decision, Some(ProgressionDecision::AddIncrement));
        assert_eq!(fact.prior_load_kg, Some(47.5));
        assert_eq!(fact.evidence_ref.as_deref(), Some("set:s-2026-12-28/2"));
        // Base rounds down to the load increment (2.5).
        assert_eq!(fact.base_load_kg, Some(50.0));

        // Amendment shape holds the prior load.
        doc.slots[0].allow_top_set = false;
        let out = prepared(&doc);
        let fact = &candidate(&out, "a").load_fact;
        assert_eq!(fact.decision, Some(ProgressionDecision::HoldLoad));
        assert_eq!(fact.base_load_kg, Some(47.5));

        // A reps-typo set is not comparable evidence.
        doc.slots[0].allow_top_set = true;
        doc.history.load_sets[1].flags = vec![SetFlag::RepsTypo];
        doc.history.load_sets[0].reps = Some(8.0);
        let out = prepared(&doc);
        assert_eq!(
            candidate(&out, "a").load_fact.decision,
            Some(ProgressionDecision::HoldLoad)
        );
    }

    #[test]
    fn lift_components_and_disabled_policy() {
        let mut doc = input();
        doc.history.lift_sets = vec![
            history_set(
                1,
                "a",
                "2026-12-14",
                Some(108.69565217391305),
                Some(5.0),
                Some(0.0),
            ),
            history_set(2, "a", "2026-12-28", Some(100.0), Some(5.0), Some(0.0)),
            history_set(3, "a", "2026-12-28", Some(90.0), Some(5.0), Some(0.0)),
        ];
        let out = prepared(&doc);
        let adjustment = &candidate(&out, "a").load_adjustment;
        assert_eq!(adjustment.lift_n_sets, 2);
        assert_eq!(adjustment.lift_last_date.as_deref(), Some("2026-12-28"));
        assert!((adjustment.lift_components["e1rm"] - 0.1).abs() < 1e-6);
        assert!((adjustment.lift_components["rir"] - 0.1).abs() < 1e-9);
        assert!(!adjustment.lift_components.contains_key("vbt"));

        doc.history.lift_policy.enabled = false;
        let out = prepared(&doc);
        let adjustment = &candidate(&out, "a").load_adjustment;
        assert!(adjustment.lift_components.is_empty());
        assert_eq!(adjustment.lift_n_sets, 0);
        assert!(adjustment.lift_last_date.is_none());
    }

    #[test]
    fn vbt_median_feeds_the_velocity_component() {
        let mut doc = input();
        doc.history
            .vbt_policy
            .family_by_exercise
            .insert("a".to_string(), Some("squat".to_string()));
        // Twelve velocity sets over three sessions at 0.50 m/s:
        // the lift median at 5 reps is 0.50.
        let mut sets = Vec::new();
        let mut id = 1;
        for date in ["2026-12-07", "2026-12-14", "2026-12-21"] {
            for _ in 0..4 {
                let mut set = history_set(id, "a", date, Some(100.0), Some(5.0), Some(2.0));
                set.velocity_mps = Some(0.50);
                sets.push(set);
                id += 1;
            }
        }
        doc.history.vbt_sets = sets;
        // Last session velocity 0.45: ratio 0.9, score 0.0 at
        // the 0.10 tolerance.
        let mut last = history_set(99, "a", "2026-12-28", Some(100.0), Some(5.0), Some(2.0));
        last.velocity_mps = Some(0.45);
        doc.history.lift_sets = vec![last];
        let out = prepared(&doc);
        let components = &candidate(&out, "a").load_adjustment.lift_components;
        assert!((components["vbt"] - 0.0).abs() < 1e-9);
    }

    #[test]
    fn continuity_fit_applies_a_tight_medium_band() {
        let mut doc = input();
        let mut sets = Vec::new();
        let mut id = 1;
        for index in 0..12 {
            let exercise = format!("return_{index}");
            doc.history.e1rm_applicable.insert(exercise.clone(), true);
            sets.push(history_set(
                id,
                &exercise,
                "2026-01-05",
                Some(100.0),
                Some(5.0),
                Some(2.0),
            ));
            id += 1;
            sets.push(history_set(
                id,
                &exercise,
                "2026-02-09",
                Some(98.0),
                Some(5.0),
                Some(2.0),
            ));
            id += 1;
        }
        doc.history.continuity_sets = sets;
        let out = prepared(&doc);
        let calibration = &out.modifiers.continuity_calibration;
        assert_eq!(calibration.n_total, 12);
        assert_eq!(
            calibration.bands.medium.status,
            ContinuityBandStatus::Applied
        );
        assert_eq!(calibration.bands.medium.factor, Some(0.98));
        assert_eq!(
            calibration.bands.short.status,
            ContinuityBandStatus::Insufficient
        );
    }

    #[test]
    fn malformed_history_fails_fast() {
        let mut doc = input();
        doc.history.e1rm_policy.source = E1rmSelector::Override;
        let mut out = doc.clone();
        assert!(prepare_history(&mut out).is_err());

        let mut doc = input();
        doc.history.load_sets = vec![
            history_set(1, "a", "2026-12-28", Some(50.0), Some(5.0), Some(2.0)),
            history_set(1, "a", "2026-12-28", Some(50.0), Some(5.0), Some(2.0)),
        ];
        let mut out = doc.clone();
        assert!(prepare_history(&mut out).is_err());

        let mut doc = input();
        doc.history.vbt_policy.reps_min = 0;
        let mut out = doc.clone();
        assert!(prepare_history(&mut out).is_err());

        // Rep caps are supplied policy: reliable above usable is
        // malformed, never silently reordered.
        let mut doc = input();
        doc.history.e1rm_policy.max_reliable_reps = 21;
        let mut out = doc.clone();
        assert!(prepare_history(&mut out).is_err());
    }

    #[test]
    fn set_flag_wire_is_typed_and_preserves_unknown_names() {
        assert_eq!(
            serde_json::to_string(&vec![SetFlag::RepsTypo]).unwrap(),
            "[\"REPS_TYPO\"]"
        );
        let flags: Vec<SetFlag> = serde_json::from_str("[\"REPS_TYPO\", \"FUTURE_FLAG\"]").unwrap();
        assert_eq!(
            flags,
            vec![SetFlag::RepsTypo, SetFlag::Other("FUTURE_FLAG".to_string())]
        );
        assert_eq!(
            serde_json::to_string(&flags).unwrap(),
            "[\"REPS_TYPO\",\"FUTURE_FLAG\"]"
        );
    }

    #[test]
    fn vbt_fit_rir_above_the_scale_is_rejected_at_decode() {
        // fit_rir_low/high are WorkingRir: a supplied 6 is the
        // warm-up sentinel leaking into a working band, malformed
        // at decode before any validation pass runs.
        let doc = input();
        let mut value = serde_json::to_value(&doc).unwrap();
        value["history"]["vbt_policy"]["fit_rir_high"] = serde_json::json!(6);
        assert!(serde_json::from_value::<ResolverInput>(value).is_err());
    }

    #[test]
    fn effort_rir_classifies_recorded_cells() {
        assert_eq!(effort_rir(Some(2.4)), WorkingRir::new(2));
        assert_eq!(effort_rir(Some(5.4)), Some(WorkingRir::MAX));
        assert_eq!(effort_rir(Some(6.0)), None);
        assert_eq!(effort_rir(Some(-1.0)), None);
        assert_eq!(effort_rir(None), None);
    }
}

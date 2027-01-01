//! Volume-history derivation from raw rows and resolved policy
//! (schema v22, issue #98 PR 4).
//!
//! The adapter supplies bounded raw rows (declared breaks,
//! applied-deload dates, current-week exemptions, the taxonomy
//! projection) and the resolved volume/budget/exposure/spinal
//! policy in the `volume` block; working sets come from
//! `history.continuity_sets`, the one working-set source. This
//! pass derives, in `prepare` after the safety pass (blocked
//! under-MEV groups read the derived active injury regions):
//!
//! * the weekly volume constraint: per-managed-group target
//!   after exemptions and done sets this week, plus the total
//!   band over every ledger key;
//! * under-MEV landmark groups: multi-week averages, judged
//!   status, declared-break reset weeks and injury-blocked
//!   groups;
//! * exposure trim facts: acute/chronic hard-set counts,
//!   sessions, coverage, gap, abstentions, signal and per-group
//!   rows;
//! * MRV prior-window counts per landmark group;
//! * the spinal week label, prior scaled cost/mix and the
//!   constraint's spent cost — one derivation, two readers.
//!
//! Windows and orderings are part of the contract and stated at
//! each derivation. Malformed rows or policy are invalid input,
//! never defaulted: unknown ledger keys, duplicate or dangling
//! break records, unregistered patterns a derivation needs the
//! key for, and supplied group orderings that disagree with the
//! policy all reject the document.

use std::collections::{BTreeMap, BTreeSet};

use crate::dates::Date;
use crate::history;
use crate::input::{
    BandFactor, BreakRow, BudgetPolicy, ExemptionRow, ExposureGroupFact, ExposurePolicy,
    ExposureSignal, GroupSets, HistorySet, IndirectCredit, LandmarkPolicy, LandmarkStatus,
    LedgerCoverage, ResolverInput, SetAccounting, SpinalPolicy, UnderMevGroup, VolumeLedgerPolicy,
    MAX_FLARE_LEVEL, SUPPORTED_SCHEMA_VERSION,
};
use crate::prepare;
use crate::read_only_history::SpinalContribution;
use crate::read_only_volume::{
    ReadOnlyExposureFacts, ReadOnlyVolumeDocument, ReadOnlyVolumeGroupFact, ReadOnlyVolumeInjury,
    ReadOnlyVolumeInjuryRegion, ReadOnlyVolumeOutput, ReadOnlyVolumeProjection, ReadOnlyVolumeSet,
    ReadOnlyVolumeSymptomRow, ReadOnlyWeeklyVolume,
};
use crate::ResolveError;

fn invalid(message: impl Into<String>) -> ResolveError {
    ResolveError::InvalidInput {
        message: message.into(),
    }
}

fn parse_date(value: &str, where_: &str) -> Result<Date, ResolveError> {
    if value.len() != 10 {
        return Err(invalid(format!(
            "volume {where_} date {value:?} is not an ISO date"
        )));
    }
    Date::parse_prefix(value)
        .ok_or_else(|| invalid(format!("volume {where_} date {value:?} is not an ISO date")))
}

/// Note rounding: half-to-even at the stated places, the shape
/// diagnostics and notes carry back verbatim.
fn round_places(value: f64, places: u32) -> f64 {
    let scale = 10_f64.powi(i32::try_from(places).unwrap_or(0));
    (value * scale).round_ties_even() / scale
}

fn check_non_negative_finite(name: &str, value: f64) -> Result<(), ResolveError> {
    if value.is_finite() && value >= 0.0 {
        Ok(())
    } else {
        Err(invalid(format!(
            "volume policy {name} must be finite and non-negative, got {value}"
        )))
    }
}

/// One narrow continuity set with its parsed date, the frame every
/// volume-history derivation filters. Continuity rows are working sets by
/// construction; a non-working row is malformed here, not a set to silently
/// skip.
struct FrameSet {
    set: ReadOnlyVolumeSet,
    date: Date,
}

/// One full continuity set with its parsed date, kept only for the spinal
/// derivation (which reads load/e1RM facts outside this task's narrow path).
struct SpinalFrameSet {
    set: HistorySet,
    date: Date,
}

impl ReadOnlyVolumeSet {
    fn from_history(set: &HistorySet) -> Self {
        Self {
            set_id: set.set_id,
            session_id: set.session_id.clone(),
            exercise_id: set.exercise_id.clone(),
            date: set.date.clone(),
            rir: set.rir,
            is_working_set: set.is_working_set,
        }
    }
}

impl ReadOnlyVolumeProjection {
    fn from_projection(projection: &crate::input::ExerciseProjection) -> Self {
        Self {
            pattern: projection.pattern.clone(),
            volume_target_key: projection.volume_target_key.clone(),
            primary_muscles: projection.primary_muscles.clone(),
            taxonomy_flags: projection.taxonomy_flags.clone(),
        }
    }
}

/// The volume/budget/exposure/injury facts a derivation reads, owned by either
/// a full session document or a narrow read-only document.
struct OwnedFacts {
    date: String,
    continuity_sets: Vec<ReadOnlyVolumeSet>,
    breaks: Vec<BreakRow>,
    deload_applied_dates: Vec<String>,
    exemptions: Vec<ExemptionRow>,
    exercise_projection: BTreeMap<String, ReadOnlyVolumeProjection>,
    ledger: VolumeLedgerPolicy,
    budget: BudgetPolicy,
    exposure: ExposurePolicy,
    tolerance: f64,
    under_mev_enabled: bool,
    active_injury_regions: Vec<String>,
    injury_regions: Vec<ReadOnlyVolumeInjuryRegion>,
}

impl OwnedFacts {
    /// Convert the full prescription document's volume facts to the narrow
    /// shapes; fields no volume-history derivation reads are dropped.
    fn from_full(input: &ResolverInput) -> Self {
        Self {
            date: input.session.date.clone(),
            continuity_sets: input
                .history
                .continuity_sets
                .iter()
                .map(ReadOnlyVolumeSet::from_history)
                .collect(),
            breaks: input.volume.breaks.clone(),
            deload_applied_dates: input.volume.deload_applied_dates.clone(),
            exemptions: input.volume.exemptions.clone(),
            exercise_projection: input
                .volume
                .exercise_projection
                .iter()
                .map(|(exercise_id, projection)| {
                    (
                        exercise_id.clone(),
                        ReadOnlyVolumeProjection::from_projection(projection),
                    )
                })
                .collect(),
            ledger: input.volume.policy.volume.clone(),
            budget: input.volume.policy.budget.clone(),
            exposure: input.volume.policy.exposure,
            tolerance: input.constraints.volume.tolerance,
            under_mev_enabled: input.under_mev.enabled,
            active_injury_regions: input.settings.injury_preference.active_regions.clone(),
            injury_regions: input
                .safety
                .injury_regions
                .iter()
                .map(|region| ReadOnlyVolumeInjuryRegion {
                    region: region.region.clone(),
                    signal_enabled: region.signal_enabled,
                    max_entry_age_days: region.max_entry_age_days,
                    direct: region.direct.clone(),
                })
                .collect(),
        }
    }

    /// Convert a narrow read-only document, supplying the Rust-derived active
    /// injury regions from the same document's bounded injury facts.
    fn from_narrow(document: &ReadOnlyVolumeDocument, active_injury_regions: Vec<String>) -> Self {
        Self {
            date: document.date.clone(),
            continuity_sets: document.continuity_sets.clone(),
            breaks: document.breaks.clone(),
            deload_applied_dates: document.deload_applied_dates.clone(),
            exemptions: document.exemptions.clone(),
            exercise_projection: document.exercise_projection.clone(),
            ledger: document.policy.volume.clone(),
            budget: document.policy.budget.clone(),
            exposure: document.policy.exposure,
            tolerance: document.tolerance,
            under_mev_enabled: document.under_mev_enabled,
            active_injury_regions,
            injury_regions: document.injury.injury_regions.clone(),
        }
    }
}

fn frame(facts: &OwnedFacts) -> Result<Vec<FrameSet>, ResolveError> {
    let mut rows = Vec::with_capacity(facts.continuity_sets.len());
    for set in &facts.continuity_sets {
        if !set.is_working_set {
            return Err(invalid(format!(
                "history.continuity_sets set {} is not a working set",
                set.set_id
            )));
        }
        rows.push(FrameSet {
            date: parse_date(&set.date, "continuity_sets")?,
            set: set.clone(),
        });
    }
    Ok(rows)
}

fn spinal_frame(out: &ResolverInput) -> Result<Vec<SpinalFrameSet>, ResolveError> {
    let mut rows = Vec::with_capacity(out.history.continuity_sets.len());
    for set in &out.history.continuity_sets {
        if !set.is_working_set {
            return Err(invalid(format!(
                "history.continuity_sets set {} is not a working set",
                set.set_id
            )));
        }
        rows.push(SpinalFrameSet {
            date: parse_date(&set.date, "continuity_sets")?,
            set: set.clone(),
        });
    }
    Ok(rows)
}

/// The ledger group a set counts toward, or `None` when the
/// exercise is unknown to the projection or carries no pattern
/// (such work is outside the ledger). An unregistered pattern
/// is malformed for a derivation that needs the key: grouping
/// it under an invented name would move volume silently.
fn ledger_group(
    projection: &BTreeMap<String, ReadOnlyVolumeProjection>,
    exercise_id: &str,
) -> Result<Option<String>, ResolveError> {
    let Some(projection) = projection.get(exercise_id) else {
        return Ok(None);
    };
    let Some(pattern) = &projection.pattern else {
        return Ok(None);
    };
    if pattern.is_empty() {
        return Ok(None);
    }
    match &projection.volume_target_key {
        Some(key) => Ok(Some(key.clone())),
        None => Err(invalid(format!(
            "volume exercise_projection {exercise_id:?} pattern {pattern:?} \
             has no registered volume key"
        ))),
    }
}

/// The ordered ledger keys: the required `budget.weekly_target`
/// group order. There is no separate compiled or duplicated key
/// list in the document.
fn ledger_keys(targets: &[GroupSets]) -> Vec<&str> {
    targets.iter().map(|row| row.group.as_str()).collect()
}

/// The managed groups: ledger keys that have a landmark, in
/// ledger order. Every landmark must be a ledger key (validated
/// separately), so this set is exactly the landmark set.
fn managed_keys<'a>(targets: &'a [GroupSets], landmarks: &[LandmarkPolicy]) -> Vec<&'a str> {
    let landmark_groups: BTreeSet<&str> = landmarks
        .iter()
        .map(|landmark| landmark.group.as_str())
        .collect();
    targets
        .iter()
        .map(|row| row.group.as_str())
        .filter(|key| landmark_groups.contains(key))
        .collect()
}

/// Validate the shared volume/budget/exposure policy and raw rows both the
/// canonical and narrow derivations read. Returns the parsed session date.
#[allow(clippy::too_many_lines)] // one exhaustive policy/row validation table
#[allow(clippy::float_cmp)] // exact equality: one policy stated twice must agree bit-for-bit
fn validate_derivation_policy(facts: &OwnedFacts) -> Result<Date, ResolveError> {
    let day = parse_date(&facts.date, "session")?;
    let ledger = &facts.ledger;
    let budget = &facts.budget;
    let exposure = &facts.exposure;

    check_non_negative_finite("constraints.volume.tolerance", facts.tolerance)?;

    let keys = ledger_keys(&budget.weekly_target);
    if keys.is_empty() {
        return Err(invalid(
            "volume policy budget.weekly_target must not be empty",
        ));
    }
    let mut seen = BTreeSet::new();
    for key in &keys {
        if key.is_empty() || !seen.insert(*key) {
            return Err(invalid(format!(
                "volume policy budget.weekly_target repeats or empties key {key:?}"
            )));
        }
    }
    if ledger.window_weeks == 0 || ledger.under_mev_weeks == 0 {
        return Err(invalid(
            "volume policy window_weeks/under_mev_weeks must be positive",
        ));
    }
    let mut landmark_groups = BTreeSet::new();
    for landmark in &ledger.landmarks {
        if landmark.group.is_empty() || !landmark_groups.insert(landmark.group.as_str()) {
            return Err(invalid(format!(
                "volume policy landmarks repeat or empty group {:?}",
                landmark.group
            )));
        }
        for (name, value) in [
            ("mev", landmark.mev),
            ("mav_low", landmark.mav_low),
            ("mav_high", landmark.mav_high),
            ("mrv", landmark.mrv),
        ] {
            check_non_negative_finite(&format!("landmarks.{}.{name}", landmark.group), value)?;
        }
    }
    if landmark_groups.is_empty() {
        return Err(invalid("volume policy landmarks must not be empty"));
    }
    for group in &landmark_groups {
        if !keys.contains(group) {
            return Err(invalid(format!(
                "volume policy landmark {group:?} is not a ledger key"
            )));
        }
    }
    for (pattern, key) in &ledger.pattern_volume_keys {
        if pattern.is_empty() || key.is_empty() {
            return Err(invalid(
                "volume policy pattern_volume_keys must not empty pattern or key",
            ));
        }
    }
    validate_indirect(&ledger.indirect_by_group, "volume.indirect_by_group")?;
    validate_indirect(&budget.indirect_by_group, "budget.indirect_by_group")?;

    for (name, targets) in [
        ("weekly_target", &budget.weekly_target),
        ("weekly_target_effective", &budget.weekly_target_effective),
    ] {
        let groups: Vec<&str> = targets.iter().map(|row| row.group.as_str()).collect();
        if groups != keys {
            return Err(invalid(format!(
                "volume policy budget.{name} groups must be the ledger keys in order"
            )));
        }
        for row in targets {
            check_non_negative_finite(&format!("budget.{name}.{}", row.group), row.sets)?;
        }
    }

    if exposure.acute_days == 0 || exposure.chronic_days == 0 {
        return Err(invalid(
            "volume policy exposure acute_days/chronic_days must be positive",
        ));
    }
    if !exposure.min_coverage.is_finite() || !(0.0..=1.0).contains(&exposure.min_coverage) {
        return Err(invalid(
            "volume policy exposure.min_coverage must be within 0..=1",
        ));
    }
    for (name, value) in [
        ("high_ratio", exposure.high_ratio),
        ("low_ratio", exposure.low_ratio),
    ] {
        if !value.is_finite() || value <= 0.0 {
            return Err(invalid(format!(
                "volume policy exposure.{name} must be finite and positive"
            )));
        }
    }

    // Raw rows: identity and dates are extraction's contract.
    let mut break_ids = BTreeSet::new();
    for row in &facts.breaks {
        if !break_ids.insert(row.break_id) {
            return Err(invalid(format!(
                "volume breaks repeat break_id {}",
                row.break_id
            )));
        }
        let starts = parse_date(&row.starts_on, "breaks.starts_on")?;
        let ends = parse_date(&row.ends_on, "breaks.ends_on")?;
        if ends < starts {
            return Err(invalid(format!(
                "volume break {} ends before it starts",
                row.break_id
            )));
        }
        if row.cancels_break_id == Some(row.break_id) {
            return Err(invalid(format!(
                "volume break {} cancels itself",
                row.break_id
            )));
        }
    }
    for row in &facts.breaks {
        if let Some(target) = row.cancels_break_id {
            if !break_ids.contains(&target) {
                return Err(invalid(format!(
                    "volume break {} cancels unknown break {target}",
                    row.break_id
                )));
            }
        }
    }
    for value in &facts.deload_applied_dates {
        parse_date(value, "deload_applied_dates")?;
    }
    for row in &facts.exemptions {
        parse_date(&row.effective_on, "exemptions.effective_on")?;
        if row.pattern.is_empty() {
            return Err(invalid("volume exemption pattern must not be empty"));
        }
    }
    for (exercise_id, projection) in &facts.exercise_projection {
        if exercise_id.is_empty() {
            return Err(invalid(
                "volume exercise_projection must not empty an exercise id",
            ));
        }
        // The projection key must agree with the supplied mapping:
        // a registered pattern carries its key, an unregistered
        // one carries none, and the absence sentinels carry none
        // (the `unknown` sentinel is its own key).
        let expected: Option<&str> = match projection.pattern.as_deref() {
            None | Some("") => None,
            Some("unknown") => Some("unknown"),
            Some(pattern) => ledger.pattern_volume_keys.get(pattern).map(String::as_str),
        };
        if projection.volume_target_key.as_deref() != expected {
            return Err(invalid(format!(
                "volume exercise_projection {exercise_id:?} volume_target_key \
                 disagrees with pattern_volume_keys"
            )));
        }
    }

    // Managed groups are exactly the landmark groups, in ledger order.
    let managed = managed_keys(&budget.weekly_target, &ledger.landmarks);
    if managed.len() != landmark_groups.len() {
        return Err(invalid(
            "volume policy managed groups must be exactly the landmark groups",
        ));
    }
    Ok(day)
}

/// Spinal policy checks shared by the session and read-only documents.
pub(crate) fn validate_spinal_policy(policy: &SpinalPolicy) -> Result<(), ResolveError> {
    for (exercise_id, cost) in &policy.costs {
        check_non_negative_finite(&format!("spinal.costs.{exercise_id}"), *cost)?;
    }
    let mut excluded = BTreeSet::new();
    for pattern in &policy.excluded_patterns {
        if pattern.is_empty() || !excluded.insert(pattern.as_str()) {
            return Err(invalid(format!(
                "volume policy spinal.excluded_patterns repeats or empties {pattern:?}"
            )));
        }
    }
    Ok(())
}

/// Full-document policy checks beyond the shared derivation facts: spinal
/// policy, supplied constraint/MRV ordering and the two spinal policy readers.
#[allow(clippy::too_many_lines)] // one exhaustive full-document validation table
#[allow(clippy::float_cmp)] // exact equality: one policy stated twice must agree bit-for-bit
fn validate_policy(out: &ResolverInput, facts: &OwnedFacts) -> Result<Date, ResolveError> {
    let day = validate_derivation_policy(facts)?;
    let volume = &out.volume;
    let policy = &volume.policy;
    let ledger = &policy.volume;

    validate_spinal_policy(&policy.spinal)?;
    for (exercise_id, projection) in &volume.exercise_projection {
        if let Some(cost) = projection.spinal_cost {
            check_non_negative_finite(
                &format!("exercise_projection.{exercise_id}.spinal_cost"),
                cost,
            )?;
        }
    }

    let constraint_groups: Vec<&str> = out
        .constraints
        .volume
        .groups
        .iter()
        .map(|group| group.group.as_str())
        .collect();
    let managed = managed_keys(&policy.budget.weekly_target, &ledger.landmarks);
    if constraint_groups != managed {
        return Err(invalid(
            "constraints.volume.groups must be the managed keys in order",
        ));
    }
    if out.trims.mrv.groups.len() != ledger.landmarks.len()
        || out
            .trims
            .mrv
            .groups
            .iter()
            .zip(ledger.landmarks.iter())
            .any(|(group, landmark)| {
                group.group != landmark.group || f64::from(group.mrv) != landmark.mrv.trunc()
            })
    {
        return Err(invalid(
            "trims.mrv.groups must be the landmark groups/MRVs in order",
        ));
    }
    // One spinal derivation, two readers: the cap and band
    // factors both blocks supply must be the same policy.
    if out.constraints.spinal.cap != out.trims.spinal.cap
        || out.constraints.spinal.set_factors != out.trims.spinal.set_factors
        || out.constraints.spinal.intensity_factors != out.trims.spinal.intensity_factors
    {
        return Err(invalid(
            "constraints.spinal and trims.spinal cap/factors must agree",
        ));
    }
    Ok(day)
}

fn validate_indirect(entries: &[IndirectCredit], where_: &str) -> Result<(), ResolveError> {
    let mut groups = BTreeSet::new();
    for entry in entries {
        if entry.group.is_empty() || !groups.insert(entry.group.as_str()) {
            return Err(invalid(format!(
                "volume policy {where_} repeats or empties group {:?}",
                entry.group
            )));
        }
        let mut targets = BTreeSet::new();
        for target in &entry.targets {
            if target.group.is_empty()
                || target.group == entry.group
                || !targets.insert(target.group.as_str())
            {
                return Err(invalid(format!(
                    "volume policy {where_}.{} has a malformed target {:?}",
                    entry.group, target.group
                )));
            }
            check_non_negative_finite(
                &format!("{where_}.{}.{}", entry.group, target.group),
                target.weight,
            )?;
        }
    }
    Ok(())
}

/// Indirect credit for one direct group, in configured order.
fn indirect_targets<'a>(
    entries: &'a [IndirectCredit],
    group: &str,
) -> impl Iterator<Item = (&'a str, f64)> {
    entries
        .iter()
        .find(|entry| entry.group == group)
        .into_iter()
        .flat_map(|entry| {
            entry
                .targets
                .iter()
                .map(|target| (target.group.as_str(), target.weight))
        })
}

/// Weekly budget facts: done sets this week and targets after
/// exemptions, per managed group, plus the total band.
///
/// Done sets count continuity working sets from Monday through
/// the session date. Including the session date is exact, not
/// an assumption: a same-date session with working sets is in
/// the frame and counts, a same-date session without working
/// sets adds nothing either way, and no same-date session means
/// no same-date rows. Direct sets credit 1.0 to their ledger
/// group; under effective accounting the configured indirect
/// credit also lands on ledger groups. Targets are the budget
/// column the panel accounting selects, less current-week
/// exemptions, floored at zero; the band is the tolerance
/// fraction of the total effective target over every ledger
/// key, summed in ledger-key order. Group targets carry the
/// note rounding (1 place) and done sets truncate to whole
/// sets, the shape selection and diagnostics have always read.
struct WeeklyVolumeFacts {
    groups: Vec<ReadOnlyVolumeGroupFact>,
    band_low_total_sets: f64,
    band_high_total_sets: f64,
}

fn derive_volume_constraint(
    facts: &OwnedFacts,
    frame: &[FrameSet],
    day: Date,
) -> Result<WeeklyVolumeFacts, ResolveError> {
    let budget = &facts.budget;
    let monday = day.monday();
    let sunday = monday.add_days(6);

    let keys = ledger_keys(&budget.weekly_target);
    let mut done: BTreeMap<&str, f64> = keys.iter().map(|key| (*key, 0.0)).collect();
    for row in frame {
        if row.date < monday || row.date > day {
            continue;
        }
        let Some(group) = ledger_group(&facts.exercise_projection, &row.set.exercise_id)? else {
            continue;
        };
        let Some(slot) = done.get_mut(group.as_str()) else {
            continue;
        };
        *slot += 1.0;
        if budget.set_accounting == SetAccounting::Effective {
            for (target, weight) in indirect_targets(&budget.indirect_by_group, &group) {
                if let Some(slot) = done.get_mut(target) {
                    *slot += weight;
                }
            }
        }
    }

    let mut exempt: BTreeMap<&str, f64> = keys.iter().map(|key| (*key, 0.0)).collect();
    for row in &facts.exemptions {
        let effective = parse_date(&row.effective_on, "exemptions.effective_on")?;
        if effective < monday || effective > sunday {
            continue;
        }
        if let Some(slot) = exempt.get_mut(row.pattern.as_str()) {
            *slot += f64::from(row.sets);
        }
    }

    let targets = match budget.set_accounting {
        SetAccounting::Effective => &budget.weekly_target_effective,
        SetAccounting::Hard => &budget.weekly_target,
    };
    let mut effective: BTreeMap<&str, f64> = BTreeMap::new();
    let mut total = 0.0;
    for row in targets {
        let value = (row.sets - exempt[row.group.as_str()]).max(0.0);
        effective.insert(row.group.as_str(), value);
        total += value;
    }
    let tolerance = facts.tolerance;
    let half_width = (tolerance * total).max(0.0);
    let managed = managed_keys(&budget.weekly_target, &facts.ledger.landmarks);
    let groups = managed
        .into_iter()
        .map(|key| {
            #[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
            let done_sets = done[key].trunc();
            ReadOnlyVolumeGroupFact {
                group: key.to_string(),
                target_sets: round_places(effective[key], 1),
                done_sets,
            }
        })
        .collect();
    Ok(WeeklyVolumeFacts {
        groups,
        band_low_total_sets: total - half_width,
        band_high_total_sets: total + half_width,
    })
}

/// Declared-break reset weeks for the under-MEV window: ISO
/// week numbers (not year/week pairs — the landmark ledger's
/// labels are week numbers, and a window crossing a year
/// boundary keeps that reading) touched by an active break
/// inside the window, clipped to the window and the session
/// date. Cancellation rows are audit records, never intervals.
fn reset_weeks(facts: &OwnedFacts, day: Date, weeks: u32) -> BTreeSet<u32> {
    let start = day
        .monday()
        .add_days(-7 * i64::from(weeks.saturating_sub(1)));
    let cancelled: BTreeSet<u64> = facts
        .breaks
        .iter()
        .filter_map(|row| row.cancels_break_id)
        .collect();
    let mut resets = BTreeSet::new();
    for row in &facts.breaks {
        if row.cancels_break_id.is_some() || cancelled.contains(&row.break_id) {
            continue;
        }
        let Ok(starts) = parse_date(&row.starts_on, "breaks.starts_on") else {
            continue;
        };
        let Ok(ends) = parse_date(&row.ends_on, "breaks.ends_on") else {
            continue;
        };
        let begins = starts.max(start);
        let finish = ends.min(day);
        if finish < begins {
            continue;
        }
        let mut cursor = begins.monday();
        while cursor <= finish {
            resets.insert(cursor.iso_week().1);
            cursor = cursor.add_days(7);
        }
    }
    resets
}

/// Injury-blocked ledger groups: the first active region (in
/// configured order) whose direct links load a managed group
/// blocks added volume for it (DEC-INJURY-12). Direct links
/// match projection exercises by id, pattern, primary muscle
/// or taxonomy flag; a direct pattern no matched exercise
/// covers still blocks its ledger group.
fn blocked_groups(facts: &OwnedFacts) -> Result<BTreeMap<String, String>, ResolveError> {
    let ledger = &facts.ledger;
    let active: BTreeSet<&str> = facts
        .active_injury_regions
        .iter()
        .map(String::as_str)
        .collect();
    let mut blocked: BTreeMap<String, String> = BTreeMap::new();
    let managed: BTreeSet<&str> = managed_keys(&facts.budget.weekly_target, &ledger.landmarks)
        .into_iter()
        .collect();
    for region in &facts.injury_regions {
        if !active.contains(region.region.as_str()) {
            continue;
        }
        let direct = &region.direct;
        let mut covered_patterns: BTreeSet<&str> = BTreeSet::new();
        let mut keys: Vec<String> = Vec::new();
        for (exercise_id, projection) in &facts.exercise_projection {
            let matched = direct.exercises.iter().any(|id| id == exercise_id)
                || projection
                    .pattern
                    .as_ref()
                    .is_some_and(|pattern| direct.patterns.iter().any(|item| item == pattern))
                || direct
                    .muscles
                    .iter()
                    .any(|muscle| projection.primary_muscles.iter().any(|item| item == muscle))
                || direct
                    .flags
                    .iter()
                    .any(|flag| projection.taxonomy_flags.iter().any(|item| item == flag));
            if !matched {
                continue;
            }
            if let Some(pattern) = &projection.pattern {
                covered_patterns.insert(pattern.as_str());
            }
            if let Some(key) = ledger_group(&facts.exercise_projection, exercise_id)? {
                keys.push(key);
            }
        }
        for pattern in &direct.patterns {
            if covered_patterns.contains(pattern.as_str()) {
                continue;
            }
            if pattern.is_empty() {
                continue;
            }
            let key = if pattern == "unknown" {
                "unknown".to_string()
            } else {
                ledger
                    .pattern_volume_keys
                    .get(pattern)
                    .cloned()
                    .ok_or_else(|| {
                        invalid(format!(
                            "volume blocked-group pattern {pattern:?} has no \
                             registered volume key"
                        ))
                    })?
            };
            keys.push(key);
        }
        for key in keys {
            if managed.contains(key.as_str()) {
                blocked.entry(key).or_insert_with(|| region.region.clone());
            }
        }
    }
    Ok(blocked)
}

/// Under-MEV landmark groups over the configured window.
///
/// The window is the session's ISO week plus the preceding
/// `under_mev_weeks - 1` weeks; sets on the session date are
/// the work being planned and never judge themselves, so the
/// frame is strictly before the session. Week labels are ISO
/// week numbers. Under unknown coverage only observed weeks
/// count in the denominator; under complete coverage every
/// calendar week does. A reset (declared-break) week is not
/// training evidence: fewer training weeks than labels judges
/// `insufficient_training` before any landmark comparison.
/// Group averages credit direct sets plus, under effective
/// accounting, indirect credit into landmark groups — an
/// indirect-only group is judged too. Groups with no observed
/// direct or indirect sets are not judged. Output is sorted
/// by group; averages carry the note rounding (2 places).
fn derive_under_mev(
    facts: &OwnedFacts,
    frame: &[FrameSet],
    day: Date,
) -> Result<Vec<UnderMevGroup>, ResolveError> {
    if !facts.under_mev_enabled {
        return Ok(Vec::new());
    }
    let ledger = &facts.ledger;
    let weeks = ledger.under_mev_weeks;
    let monday = day.monday();
    let start = monday.add_days(-7 * i64::from(weeks.saturating_sub(1)));
    let calendar_labels: Vec<u32> = (0..weeks)
        .map(|offset| {
            monday
                .add_days(-7 * i64::from(weeks - 1 - offset))
                .iso_week()
                .1
        })
        .collect();

    // Direct totals per group and observed week labels. A set
    // whose exercise has no pattern is outside the ledger; the
    // empty pattern is its own untargeted group, as recorded.
    let mut direct: BTreeMap<String, f64> = BTreeMap::new();
    let mut observed: BTreeSet<u32> = BTreeSet::new();
    let mut indirect: BTreeMap<String, f64> = BTreeMap::new();
    let landmark_groups: BTreeSet<&str> = ledger
        .landmarks
        .iter()
        .map(|landmark| landmark.group.as_str())
        .collect();
    for row in frame {
        if row.date < start || row.date >= day {
            continue;
        }
        let Some(projection) = facts.exercise_projection.get(&row.set.exercise_id) else {
            continue;
        };
        let Some(pattern) = &projection.pattern else {
            continue;
        };
        observed.insert(row.date.iso_week().1);
        let group = if pattern.is_empty() {
            String::new()
        } else {
            match ledger_group(&facts.exercise_projection, &row.set.exercise_id)? {
                Some(key) => key,
                None => continue,
            }
        };
        *direct.entry(group.clone()).or_insert(0.0) += 1.0;
        if ledger.set_accounting == SetAccounting::Effective {
            for (target, weight) in indirect_targets(&ledger.indirect_by_group, &group) {
                if landmark_groups.contains(target) {
                    *indirect.entry(target.to_string()).or_insert(0.0) += weight;
                }
            }
        }
    }
    if observed.is_empty() {
        return Ok(Vec::new());
    }
    let labels: Vec<u32> = match ledger.ledger_coverage {
        LedgerCoverage::Unknown => observed.iter().copied().collect(),
        LedgerCoverage::Complete => calendar_labels,
    };
    let resets = reset_weeks(facts, day, weeks);
    let training_weeks = labels
        .iter()
        .filter(|week| observed.contains(week) && !resets.contains(week))
        .count();
    #[allow(clippy::cast_precision_loss)]
    let denominator = labels.len().max(1) as f64;

    let blocked = blocked_groups(facts)?;
    let mut groups: BTreeSet<String> = direct.keys().cloned().collect();
    groups.extend(indirect.keys().cloned());
    let mut derived = Vec::new();
    for group in groups {
        let average = (direct.get(&group).copied().unwrap_or(0.0)
            + indirect.get(&group).copied().unwrap_or(0.0))
            / denominator;
        let landmark = ledger
            .landmarks
            .iter()
            .find(|landmark| landmark.group == group);
        let status = match landmark {
            None => LandmarkStatus::Untargeted,
            Some(_) if training_weeks < labels.len() => LandmarkStatus::InsufficientTraining,
            Some(landmark) if average < landmark.mev => LandmarkStatus::Under,
            Some(landmark) if average > landmark.mrv => LandmarkStatus::Over,
            Some(landmark) if average > landmark.mav_high => LandmarkStatus::High,
            Some(_) => LandmarkStatus::Within,
        };
        derived.push(UnderMevGroup {
            mev: landmark.map_or(0.0, |landmark| landmark.mev),
            average_sets: round_places(average, 2),
            weeks,
            status,
            blocked_region: blocked.get(&group).cloned(),
            group,
        });
    }
    Ok(derived)
}

/// Exposure trim facts: acute vs chronic hard-set exposure.
///
/// Acute is the `acute_days` ending on the session date;
/// chronic is the `chronic_days` immediately before it. The
/// frame also reaches one week before chronic: a group whose
/// only sets sit in that earlier week still appears, with zero
/// counts and an unknown signal. A hard set is a working set
/// with recorded RIR at or below the effort ceiling; missing
/// RIR is neither hard nor easy and lowers chronic coverage.
/// Abstentions evaluate in the stated order — break, deload,
/// sessions, coverage, zero baseline, gap — and any abstention
/// judges the overall signal unknown. Group signals judge
/// their own ratio alone. The overall ratio is unrounded;
/// group baseline/ratio carry the note rounding (2 places).
/// Groups are sorted by name; unknown exercises and
/// pattern-less work group as `unknown`.
#[allow(clippy::too_many_lines)] // one linear derivation, kept in reading order
fn derive_exposure(
    facts: &OwnedFacts,
    frame: &[FrameSet],
    day: Date,
) -> Result<ReadOnlyExposureFacts, ResolveError> {
    let policy = &facts.exposure;
    let acute_start = day.add_days(-(i64::from(policy.acute_days) - 1));
    let chronic_end = acute_start.add_days(-1);
    let chronic_start = chronic_end.add_days(-(i64::from(policy.chronic_days) - 1));
    let load_start = chronic_start.add_days(-7);

    let hard = |row: &FrameSet| -> bool {
        row.set
            .rir
            .is_some_and(|rir| rir.is_finite() && rir <= f64::from(policy.effort_max_rir))
    };
    let group_of = |exercise_id: &str| -> Result<String, ResolveError> {
        Ok(ledger_group(&facts.exercise_projection, exercise_id)?
            .unwrap_or_else(|| "unknown".to_string()))
    };

    let mut acute_hard = 0_u32;
    let mut chronic_hard = 0_u32;
    let mut chronic_sessions: BTreeSet<&str> = BTreeSet::new();
    let mut chronic_sets = 0_u32;
    let mut chronic_rated = 0_u32;
    let mut chronic_dates: BTreeSet<Date> = BTreeSet::new();
    let mut frame_any = false;
    // group -> (acute hard, chronic hard)
    let mut per_group: BTreeMap<String, (u32, u32)> = BTreeMap::new();
    for row in frame {
        if row.date < load_start || row.date > day {
            continue;
        }
        frame_any = true;
        let group = group_of(&row.set.exercise_id)?;
        let entry = per_group.entry(group).or_insert((0, 0));
        if row.date >= acute_start && hard(row) {
            acute_hard += 1;
            entry.0 += 1;
        }
        if row.date >= chronic_start && row.date <= chronic_end {
            chronic_sets += 1;
            chronic_sessions.insert(row.set.session_id.as_str());
            chronic_dates.insert(row.date);
            if row.set.rir.is_some_and(f64::is_finite) {
                chronic_rated += 1;
            }
            if hard(row) {
                chronic_hard += 1;
                entry.1 += 1;
            }
        }
    }

    let weeks = f64::from(policy.chronic_days) / 7.0;
    let ratio_of = |acute: u32, chronic: u32| -> Option<f64> {
        if chronic == 0 || weeks <= 0.0 {
            None
        } else {
            Some(f64::from(acute) / (f64::from(chronic) / weeks))
        }
    };
    let signal_of = |ratio: Option<f64>| -> ExposureSignal {
        match ratio {
            None => ExposureSignal::Unknown,
            Some(value) if value >= policy.high_ratio => ExposureSignal::High,
            Some(value) if value <= policy.low_ratio => ExposureSignal::Low,
            Some(_) => ExposureSignal::Normal,
        }
    };
    let ratio = ratio_of(acute_hard, chronic_hard);
    let coverage = if chronic_sets == 0 {
        0.0
    } else {
        f64::from(chronic_rated) / f64::from(chronic_sets)
    };
    let gap = if frame_any {
        let mut points: Vec<Date> = vec![chronic_start];
        points.extend(chronic_dates.iter().copied());
        points.push(chronic_end);
        points
            .windows(2)
            .map(|pair| pair[1].days_between(pair[0]))
            .max()
            .unwrap_or(0)
    } else {
        0
    };

    let cancelled: BTreeSet<u64> = facts
        .breaks
        .iter()
        .filter_map(|row| row.cancels_break_id)
        .collect();
    let break_in_window = facts.breaks.iter().any(|row| {
        if row.cancels_break_id.is_some() || cancelled.contains(&row.break_id) {
            return false;
        }
        let (Ok(starts), Ok(ends)) = (
            parse_date(&row.starts_on, "breaks.starts_on"),
            parse_date(&row.ends_on, "breaks.ends_on"),
        ) else {
            return false;
        };
        starts <= day && ends >= chronic_start
    });
    let deload_in_window = facts.deload_applied_dates.iter().any(|value| {
        parse_date(value, "deload_applied_dates")
            .is_ok_and(|date| date >= chronic_start && date <= day)
    });

    let mut abstain: Vec<String> = Vec::new();
    if break_in_window {
        abstain.push("break_in_window".to_string());
    }
    if deload_in_window {
        abstain.push("deload_in_window".to_string());
    }
    #[allow(clippy::cast_possible_truncation)]
    if (chronic_sessions.len() as u32) < policy.min_sessions {
        abstain.push("insufficient_sessions".to_string());
    }
    if coverage < policy.min_coverage {
        abstain.push("low_coverage".to_string());
    }
    if chronic_hard == 0 {
        abstain.push("zero_baseline".to_string());
    }
    if gap > i64::from(policy.gap_days) {
        abstain.push("gap_in_window".to_string());
    }

    let signal = if abstain.is_empty() {
        signal_of(ratio)
    } else {
        ExposureSignal::Unknown
    };
    let groups = per_group
        .into_iter()
        .map(|(group, (acute, chronic))| {
            let group_ratio = ratio_of(acute, chronic);
            ExposureGroupFact {
                group,
                acute_hard_sets: acute,
                chronic_hard_sets: chronic,
                baseline: round_places(
                    if chronic == 0 {
                        0.0
                    } else {
                        f64::from(chronic) / weeks
                    },
                    2,
                ),
                ratio: group_ratio.map(|value| round_places(value, 2)),
                signal: signal_of(group_ratio),
            }
        })
        .collect();
    Ok(ReadOnlyExposureFacts {
        acute_hard_sets: acute_hard,
        chronic_hard_sets: chronic_hard,
        ratio,
        signal,
        abstain,
        groups,
    })
}

/// MRV prior counts: working sets in the 7 days before the
/// session date (same-date work is what the plan replaces),
/// by ledger group, filled into the supplied landmark order.
fn derive_mrv(
    facts: &OwnedFacts,
    frame: &[FrameSet],
    day: Date,
    groups: &mut [crate::input::MrvGroupFact],
) -> Result<(), ResolveError> {
    let start = day.add_days(-7);
    let mut counts: BTreeMap<String, u32> = BTreeMap::new();
    for row in frame {
        if row.date <= start || row.date >= day {
            continue;
        }
        if let Some(group) = ledger_group(&facts.exercise_projection, &row.set.exercise_id)? {
            *counts.entry(group).or_insert(0) += 1;
        }
    }
    for group in groups {
        group.prior_sets = counts.get(&group.group).copied().unwrap_or(0);
    }
    Ok(())
}

fn band_factor(value: Option<f64>, bands: &[BandFactor]) -> f64 {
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

/// Which sets of the current ISO week count.
///
/// Prescription runs before the session, so same-date work is what
/// the plan replaces; a read-only surface reports completed work and
/// counts it.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum HistoryCutoff {
    BeforeDate(Date),
    ThroughDate(Date),
}

impl HistoryCutoff {
    pub(crate) fn date(self) -> Date {
        match self {
            Self::BeforeDate(day) | Self::ThroughDate(day) => day,
        }
    }

    pub(crate) fn includes(self, date: Date) -> bool {
        match self {
            Self::BeforeDate(day) => date < day,
            Self::ThroughDate(day) => date <= day,
        }
    }
}

/// The raw fields of one working set the spinal derivation reads.
pub(crate) struct SpinalSet<'a> {
    pub session_id: &'a str,
    pub exercise_id: &'a str,
    pub date: Date,
    pub load_kg: Option<f64>,
    pub reps: Option<f64>,
    pub rir: Option<f64>,
}

/// One exercise's spinal classification.
pub(crate) struct SpinalClass<'a> {
    pub pattern: Option<&'a str>,
    pub high_fatigue_spinal: bool,
    pub spinal_cost: Option<f64>,
    pub e1rm_applicable: bool,
}

/// Resolved spinal policy, borrowed from whichever document supplied it.
pub(crate) struct SpinalRules<'a> {
    pub policy: &'a SpinalPolicy,
    pub set_factors: &'a [BandFactor],
    pub intensity_factors: &'a [BandFactor],
    pub max_usable_reps: u32,
}

/// The weekly total with its (session, exercise) breakdown.
pub(crate) struct WeeklySpinal {
    pub cost: f64,
    /// In (session, exercise) order, the order `cost` accumulates in.
    pub contributions: Vec<SpinalContribution>,
    /// High-fatigue work left uncounted because no base cost is known.
    pub unknown_cost: BTreeSet<String>,
}

/// Spinal week, prior cost/mix and spent: one derivation.
///
/// Exposures are this ISO week's working sets up to the
/// cutoff, grouped by (session, exercise). An exposure
/// counts only for high-fatigue-spinal work whose pattern is
/// not excluded and whose base cost is known (policy cost
/// first, taxonomy cost second); unknown cost never reads as
/// zero. Cost is base x set-count band factor x intensity band
/// factor. Intensity is the mean load/e1RM over sets that
/// carry both — a set with no usable e1RM poisons its group's
/// mean to unknown (factor 1.0), while a recorded zero load is
/// excluded from the mean and does not poison it. Per-set
/// e1RM derives from the history e1RM policy/applicability.
/// Mix counts exposures per exercise, sorted by exercise id.
pub(crate) fn weekly_spinal<'a>(
    sets: impl Iterator<Item = SpinalSet<'a>>,
    class_of: impl Fn(&str) -> Option<SpinalClass<'a>>,
    rules: &SpinalRules<'_>,
    cutoff: HistoryCutoff,
) -> WeeklySpinal {
    let monday = cutoff.date().monday();
    // (session, exercise) -> (sets, intensity sum, intensity count, poisoned)
    let mut groups: BTreeMap<(&str, &str), (u32, f64, u32, bool)> = BTreeMap::new();
    for row in sets {
        if row.date < monday || !cutoff.includes(row.date) {
            continue;
        }
        let entry = groups
            .entry((row.session_id, row.exercise_id))
            .or_insert((0, 0.0, 0, false));
        entry.0 += 1;
        if row.load_kg == Some(0.0) {
            continue;
        }
        let applicable = class_of(row.exercise_id).is_some_and(|class| class.e1rm_applicable);
        let e1rm = history::set_e1rm_kg(
            row.load_kg,
            row.reps,
            row.rir,
            applicable,
            rules.max_usable_reps,
        );
        match (row.load_kg, e1rm) {
            (Some(load), Some(kg)) if kg != 0.0 => {
                entry.1 += load / kg;
                entry.2 += 1;
            }
            _ => {
                entry.3 = true;
            }
        }
    }

    let mut week = WeeklySpinal {
        cost: 0.0,
        contributions: Vec::new(),
        unknown_cost: BTreeSet::new(),
    };
    for ((session_id, exercise_id), (sets, intensity_sum, intensity_count, poisoned)) in groups {
        let Some(class) = class_of(exercise_id) else {
            continue;
        };
        if !class.high_fatigue_spinal {
            continue;
        }
        if class.pattern.is_some_and(|pattern| {
            rules
                .policy
                .excluded_patterns
                .iter()
                .any(|excluded| excluded == pattern)
        }) {
            continue;
        }
        let base = rules
            .policy
            .costs
            .get(exercise_id)
            .copied()
            .or(class.spinal_cost);
        let Some(base_cost) = base else {
            week.unknown_cost.insert(exercise_id.to_string());
            continue;
        };
        let intensity = if poisoned || intensity_count == 0 {
            None
        } else {
            Some(intensity_sum / f64::from(intensity_count))
        };
        let set_factor = band_factor(Some(f64::from(sets)), rules.set_factors);
        let intensity_factor = band_factor(intensity, rules.intensity_factors);
        let cost = base_cost * (set_factor * intensity_factor);
        week.cost += cost;
        week.contributions.push(SpinalContribution {
            session_id: session_id.to_string(),
            exercise_id: exercise_id.to_string(),
            sets,
            intensity,
            base_cost,
            set_factor,
            intensity_factor,
            cost,
        });
    }
    week
}

/// The prescription path's reading of [`weekly_spinal`]: work before
/// the session date, written into both spinal readers.
fn derive_spinal(out: &mut ResolverInput, frame: &[SpinalFrameSet], day: Date) {
    let week = weekly_spinal(
        frame.iter().map(|row| SpinalSet {
            session_id: &row.set.session_id,
            exercise_id: &row.set.exercise_id,
            date: row.date,
            load_kg: row.set.load_kg,
            reps: row.set.reps,
            rir: row.set.rir,
        }),
        |exercise_id| {
            out.volume
                .exercise_projection
                .get(exercise_id)
                .map(|projection| SpinalClass {
                    pattern: projection.pattern.as_deref(),
                    high_fatigue_spinal: projection.high_fatigue_spinal,
                    spinal_cost: projection.spinal_cost,
                    e1rm_applicable: history::applicable(&out.history, exercise_id),
                })
        },
        &SpinalRules {
            policy: &out.volume.policy.spinal,
            set_factors: &out.constraints.spinal.set_factors,
            intensity_factors: &out.constraints.spinal.intensity_factors,
            max_usable_reps: out.history.e1rm_policy.max_usable_reps,
        },
        HistoryCutoff::BeforeDate(day),
    );
    let mut mix: BTreeMap<String, u32> = BTreeMap::new();
    for contribution in week.contributions {
        *mix.entry(contribution.exercise_id).or_insert(0) += 1;
    }

    out.constraints.spinal.spent = week.cost;
    out.trims.spinal.week = day.iso_week_label();
    out.trims.spinal.prior_cost = week.cost;
    out.trims.spinal.prior_mix = mix
        .into_iter()
        .map(|(exercise_id, exposures)| crate::input::SpinalMixEntry {
            exercise_id,
            exposures,
        })
        .collect();
}

impl prepare::SymptomLike for ReadOnlyVolumeSymptomRow {
    fn log_id(&self) -> u64 {
        self.log_id
    }

    fn region(&self) -> &str {
        &self.region
    }

    fn logged_on(&self) -> &str {
        &self.logged_on
    }

    fn recorded_on(&self) -> &str {
        &self.recorded_on
    }

    fn timing(&self) -> &str {
        &self.timing
    }
}

/// Active injury regions from the narrow document's bounded injury facts, in
/// configured region order, using the same known-as-of reading rules as the
/// safety pass.
fn active_injury_regions(
    injury: &ReadOnlyVolumeInjury,
    day: Date,
) -> Result<Vec<String>, ResolveError> {
    let mut regions = BTreeSet::new();
    for region in &injury.injury_regions {
        if region.region.is_empty() || !regions.insert(region.region.as_str()) {
            return Err(invalid(format!(
                "volume injury.injury_regions has an empty or duplicate region {:?}",
                region.region
            )));
        }
        if region.max_entry_age_days == 0 {
            return Err(invalid(format!(
                "volume injury.injury_regions.{} max_entry_age_days must be positive",
                region.region
            )));
        }
    }
    let mut log_ids = BTreeSet::new();
    for row in &injury.symptom_rows {
        if !log_ids.insert(row.log_id) {
            return Err(invalid(format!(
                "volume injury.symptom_rows has duplicate log_id {}",
                row.log_id
            )));
        }
        if row.level > MAX_FLARE_LEVEL {
            return Err(invalid(format!(
                "volume injury.symptom_rows log_id {} level {} is off the symptom scale",
                row.log_id, row.level
            )));
        }
        if Date::parse_prefix(&row.logged_on).is_none()
            || Date::parse_prefix(&row.recorded_on).is_none()
        {
            return Err(invalid(format!(
                "volume injury.symptom_rows log_id {} has a malformed logged_on/recorded_on date",
                row.log_id
            )));
        }
    }
    let mut active = Vec::new();
    for region in &injury.injury_regions {
        if !region.signal_enabled {
            continue;
        }
        let Some(latest) =
            prepare::latest_symptom_like(&injury.symptom_rows, &region.region, day, true)
        else {
            continue;
        };
        let Some(logged) = Date::parse_prefix(&latest.logged_on) else {
            return Err(invalid(format!(
                "volume injury symptom row {} has a malformed logged_on date",
                latest.log_id
            )));
        };
        if latest.level > 0 && day.days_between(logged) <= i64::from(region.max_entry_age_days) {
            active.push(region.region.clone());
        }
    }
    Ok(active)
}

/// Derive the narrow read-only volume-history facts without building a full
/// resolver document or running selection search.
pub(crate) fn derive_read_only_volume(
    document: &ReadOnlyVolumeDocument,
) -> Result<ReadOnlyVolumeOutput, ResolveError> {
    if document.schema_version != SUPPORTED_SCHEMA_VERSION {
        return Err(ResolveError::UnsupportedSchemaVersion {
            found: serde_json::json!(document.schema_version),
            supported: vec![SUPPORTED_SCHEMA_VERSION],
        });
    }
    let day = parse_date(&document.date, "session")?;
    let active_injury_regions = active_injury_regions(&document.injury, day)?;
    let owned = OwnedFacts::from_narrow(document, active_injury_regions);
    let day = validate_derivation_policy(&owned)?;
    let frame = frame(&owned)?;
    let weekly = derive_volume_constraint(&owned, &frame, day)?;
    let under_mev = derive_under_mev(&owned, &frame, day)?;
    let exposure = derive_exposure(&owned, &frame, day)?;
    Ok(ReadOnlyVolumeOutput {
        schema_version: document.schema_version,
        weekly_volume: ReadOnlyWeeklyVolume {
            groups: weekly.groups,
            band_low_total_sets: weekly.band_low_total_sets,
            band_high_total_sets: weekly.band_high_total_sets,
        },
        under_mev,
        exposure,
    })
}

/// Derive every volume-history fact into the document.
///
/// Runs after the safety pass: blocked under-MEV groups read
/// the derived active injury regions.
///
/// # Errors
/// [`ResolveError::InvalidInput`] when a raw row or policy
/// value is missing or malformed.
pub fn prepare_volume(out: &mut ResolverInput) -> Result<(), ResolveError> {
    let owned = OwnedFacts::from_full(out);
    let day = validate_policy(out, &owned)?;
    let frame = frame(&owned)?;
    let weekly = derive_volume_constraint(&owned, &frame, day)?;
    let under_mev = derive_under_mev(&owned, &frame, day)?;
    let exposure = derive_exposure(&owned, &frame, day)?;

    out.constraints.volume.band_low_total_sets = weekly.band_low_total_sets;
    out.constraints.volume.band_high_total_sets = weekly.band_high_total_sets;
    for group in &mut out.constraints.volume.groups {
        if let Some(fact) = weekly.groups.iter().find(|fact| fact.group == group.group) {
            group.target_sets = fact.target_sets;
            group.done_sets = fact.done_sets;
        }
    }
    out.under_mev.groups = under_mev;
    out.trims.exposure.signal = exposure.signal;
    out.trims.exposure.ratio = exposure.ratio;
    out.trims.exposure.abstain = exposure.abstain;
    out.trims.exposure.groups = exposure.groups;
    derive_mrv(&owned, &frame, day, &mut out.trims.mrv.groups)?;
    let spinal = spinal_frame(out)?;
    derive_spinal(out, &spinal, day);
    Ok(())
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{
        BreakRow, ExemptionRow, ExerciseProjection, GroupSets, HistorySet, IndirectTarget,
        LandmarkPolicy, MrvGroupFact, SymptomRow, VolumeGroupConstraint,
    };
    use crate::read_only_volume::{
        ReadOnlyExposureFacts, ReadOnlyVolumeInjury, ReadOnlyVolumeInjuryRegion,
        ReadOnlyVolumePolicy, ReadOnlyVolumeSymptomRow, ReadOnlyWeeklyVolume,
    };
    use crate::test_support::input;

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

    fn projection(pattern: &str, key: &str) -> ExerciseProjection {
        ExerciseProjection {
            label: "test".to_string(),
            pattern: Some(pattern.to_string()),
            volume_target_key: Some(key.to_string()),
            primary_muscles: Vec::new(),
            taxonomy_flags: Vec::new(),
            high_fatigue_spinal: false,
            spinal_cost: None,
        }
    }

    /// Minimal input is Monday 2027-01-04 with a squat ledger.
    fn doc() -> ResolverInput {
        let mut out = input();
        out.volume
            .exercise_projection
            .insert("squat_a".to_string(), projection("squat", "squat"));
        out
    }

    /// The narrow document carrying exactly the facts a full document carries,
    /// assembled from the same conversion the canonical path uses.
    fn narrow_from_full(input: &ResolverInput) -> ReadOnlyVolumeDocument {
        ReadOnlyVolumeDocument {
            schema_version: input.schema_version,
            date: input.session.date.clone(),
            continuity_sets: input
                .history
                .continuity_sets
                .iter()
                .map(ReadOnlyVolumeSet::from_history)
                .collect(),
            breaks: input.volume.breaks.clone(),
            deload_applied_dates: input.volume.deload_applied_dates.clone(),
            exemptions: input.volume.exemptions.clone(),
            exercise_projection: input
                .volume
                .exercise_projection
                .iter()
                .map(|(id, projection)| {
                    (
                        id.clone(),
                        ReadOnlyVolumeProjection::from_projection(projection),
                    )
                })
                .collect(),
            policy: ReadOnlyVolumePolicy {
                volume: input.volume.policy.volume.clone(),
                budget: input.volume.policy.budget.clone(),
                exposure: input.volume.policy.exposure,
            },
            tolerance: input.constraints.volume.tolerance,
            under_mev_enabled: input.under_mev.enabled,
            injury: ReadOnlyVolumeInjury {
                symptom_rows: input
                    .safety
                    .symptom_rows
                    .iter()
                    .map(|row| ReadOnlyVolumeSymptomRow {
                        log_id: row.log_id,
                        region: row.region.clone(),
                        logged_on: row.logged_on.clone(),
                        recorded_on: row.recorded_on.clone(),
                        timing: row.timing.clone(),
                        level: row.level,
                    })
                    .collect(),
                injury_regions: input
                    .safety
                    .injury_regions
                    .iter()
                    .map(|region| ReadOnlyVolumeInjuryRegion {
                        region: region.region.clone(),
                        signal_enabled: region.signal_enabled,
                        max_entry_age_days: region.max_entry_age_days,
                        direct: region.direct.clone(),
                    })
                    .collect(),
            },
        }
    }

    fn canonical_output(prepared: &ResolverInput) -> ReadOnlyVolumeOutput {
        let exposure = &prepared.trims.exposure;
        ReadOnlyVolumeOutput {
            schema_version: prepared.schema_version,
            weekly_volume: ReadOnlyWeeklyVolume {
                groups: prepared
                    .constraints
                    .volume
                    .groups
                    .iter()
                    .map(|group| ReadOnlyVolumeGroupFact {
                        group: group.group.clone(),
                        target_sets: group.target_sets,
                        done_sets: group.done_sets,
                    })
                    .collect(),
                band_low_total_sets: prepared.constraints.volume.band_low_total_sets,
                band_high_total_sets: prepared.constraints.volume.band_high_total_sets,
            },
            under_mev: prepared.under_mev.groups.clone(),
            exposure: ReadOnlyExposureFacts {
                acute_hard_sets: exposure
                    .groups
                    .iter()
                    .map(|group| group.acute_hard_sets)
                    .sum(),
                chronic_hard_sets: exposure
                    .groups
                    .iter()
                    .map(|group| group.chronic_hard_sets)
                    .sum(),
                ratio: exposure.ratio,
                signal: exposure.signal,
                abstain: exposure.abstain.clone(),
                groups: exposure.groups.clone(),
            },
        }
    }

    #[test]
    fn narrow_document_matches_full_document_derivation_exactly() {
        let mut scenarios: Vec<ResolverInput> = Vec::new();

        // Weekly constraint with done sets, an exemption and a band.
        let mut weekly = doc();
        weekly.history.continuity_sets = (1..=3)
            .map(|id| set(id, "s1", "squat_a", "2027-01-04"))
            .collect();
        weekly.volume.exemptions.push(ExemptionRow {
            effective_on: "2027-01-05".to_string(),
            pattern: "squat".to_string(),
            sets: 1,
        });
        scenarios.push(weekly);

        // Under-MEV over prior weeks, including an indirect-only group.
        let mut under = doc();
        under.under_mev.enabled = true;
        under.history.continuity_sets = vec![
            set(1, "s1", "squat_a", "2026-12-22"),
            set(2, "s2", "squat_a", "2026-12-29"),
        ];
        under.volume.policy.budget.weekly_target.push(GroupSets {
            group: "core".to_string(),
            sets: 6.0,
        });
        under
            .volume
            .policy
            .budget
            .weekly_target_effective
            .push(GroupSets {
                group: "core".to_string(),
                sets: 6.0,
            });
        under.volume.policy.volume.landmarks.push(LandmarkPolicy {
            group: "core".to_string(),
            mev: 3.0,
            mav_low: 4.0,
            mav_high: 9.0,
            mrv: 12.0,
        });
        under.volume.policy.volume.indirect_by_group = vec![IndirectCredit {
            group: "squat".to_string(),
            targets: vec![IndirectTarget {
                group: "core".to_string(),
                weight: 0.25,
            }],
        }];
        under.volume.policy.budget.indirect_by_group =
            under.volume.policy.volume.indirect_by_group.clone();
        under.volume.policy.volume.set_accounting = SetAccounting::Effective;
        under.volume.policy.budget.set_accounting = SetAccounting::Effective;
        under.trims.mrv.groups.push(MrvGroupFact {
            group: "core".to_string(),
            mrv: 12,
            prior_sets: 0,
        });
        under.constraints.volume.groups.push(VolumeGroupConstraint {
            group: "core".to_string(),
            target_sets: 0.0,
            done_sets: 0.0,
        });
        scenarios.push(under);

        // Injury blocking: configured region order and direct pattern matching.
        let mut injured = doc();
        injured.under_mev.enabled = true;
        injured.history.continuity_sets = vec![set(1, "s1", "squat_a", "2026-12-29")];
        injured.safety.injury_regions[0]
            .direct
            .patterns
            .push("squat".to_string());
        injured.safety.symptom_rows.push(SymptomRow {
            log_id: 2,
            region: "low_back".to_string(),
            logged_on: "2027-01-03".to_string(),
            recorded_on: "2027-01-03".to_string(),
            timing: "morning".to_string(),
            level: 2,
            attributed_session_id: None,
            attributed_exercise_id: None,
            attribution_confidence: None,
        });
        scenarios.push(injured);

        // Exposure abstentions: break, deload, missing RIR and an unknown lift.
        let mut abstaining = doc();
        abstaining.volume.breaks.push(BreakRow {
            break_id: 1,
            starts_on: "2026-12-20".to_string(),
            ends_on: "2026-12-26".to_string(),
            cancels_break_id: None,
        });
        abstaining.volume.deload_applied_dates = vec!["2026-12-22".to_string()];
        abstaining.history.continuity_sets = vec![
            set(1, "s1", "squat_a", "2026-12-22"),
            HistorySet {
                rir: None,
                ..set(2, "s2", "unknown_lift", "2026-12-23")
            },
        ];
        scenarios.push(abstaining);

        // Complete coverage plus a declared-break reset week.
        let mut reset = doc();
        reset.under_mev.enabled = true;
        reset.volume.policy.volume.ledger_coverage = LedgerCoverage::Complete;
        reset.volume.breaks.push(BreakRow {
            break_id: 1,
            starts_on: "2026-12-28".to_string(),
            ends_on: "2026-12-30".to_string(),
            cancels_break_id: None,
        });
        reset.history.continuity_sets = vec![
            set(1, "s1", "squat_a", "2026-12-22"),
            set(2, "s2", "squat_a", "2026-12-29"),
        ];
        scenarios.push(reset);

        for input in &scenarios {
            let prepared = crate::prepare::prepare(input).expect("full preparation must derive");
            let narrow = narrow_from_full(input);
            let expected = canonical_output(&prepared);
            let actual = derive_read_only_volume(&narrow).expect("narrow derivation must derive");
            assert_eq!(actual, expected);

            let json = serde_json::to_string(&narrow).unwrap();
            let parsed: ReadOnlyVolumeDocument = serde_json::from_str(&json).unwrap();
            assert_eq!(derive_read_only_volume(&parsed).unwrap(), expected);
        }
    }

    #[test]
    fn narrow_document_rejects_unsupported_schema_version() {
        let mut narrow = narrow_from_full(&doc());
        narrow.schema_version = SUPPORTED_SCHEMA_VERSION + 1;
        assert_eq!(
            derive_read_only_volume(&narrow).unwrap_err().code(),
            "unsupported_schema_version"
        );
    }

    #[test]
    fn volume_constraint_derives_done_target_and_band() {
        let mut out = doc();
        // Three squat sets today (Monday) plus an exemption.
        out.history.continuity_sets = (1..=3)
            .map(|id| set(id, "s1", "squat_a", "2027-01-04"))
            .collect();
        out.volume.exemptions.push(ExemptionRow {
            effective_on: "2027-01-05".to_string(),
            pattern: "squat".to_string(),
            sets: 1,
        });
        prepare_volume(&mut out).unwrap();
        let group = &out.constraints.volume.groups[0];
        assert_eq!(group.done_sets, 3.0);
        // Target 6 less 1 exempt, note-rounded.
        assert_eq!(group.target_sets, 5.0);
        // Band over the single ledger key at tolerance 0.1.
        assert!((out.constraints.volume.band_low_total_sets - 4.5).abs() < 1e-9);
        assert!((out.constraints.volume.band_high_total_sets - 5.5).abs() < 1e-9);
    }

    #[test]
    fn under_mev_judges_average_status_and_blocked_region() {
        let mut out = doc();
        out.under_mev.enabled = true;
        // One squat set in each of the two prior weeks, none this
        // week: observed weeks 2 of 3 under unknown coverage.
        out.history.continuity_sets = vec![
            set(1, "s1", "squat_a", "2026-12-22"),
            set(2, "s2", "squat_a", "2026-12-29"),
        ];
        prepare_volume(&mut out).unwrap();
        assert_eq!(out.under_mev.groups.len(), 1);
        let group = &out.under_mev.groups[0];
        assert_eq!(group.group, "squat");
        assert_eq!(group.average_sets, 1.0);
        assert_eq!(group.weeks, 3);
        // Landmark MEV 6 in test support; average 1 is under, but
        // only 2 of 2 labelled weeks trained, so judged under.
        assert_eq!(group.status, LandmarkStatus::Under);
        assert_eq!(group.blocked_region, None);
    }

    #[test]
    fn exposure_abstains_without_evidence() {
        let mut out = doc();
        out.history.continuity_sets.clear();
        prepare_volume(&mut out).unwrap();
        assert_eq!(out.trims.exposure.signal, ExposureSignal::Unknown);
        assert_eq!(out.trims.exposure.ratio, None);
        assert_eq!(
            out.trims.exposure.abstain,
            vec!["insufficient_sessions", "low_coverage", "zero_baseline",]
        );
        assert!(out.trims.exposure.groups.is_empty());
    }

    #[test]
    fn spinal_prior_cost_and_spent_share_one_derivation() {
        let mut out = doc();
        // Session is Monday; prior work this week cannot exist
        // before Monday, so move the session to Wednesday.
        out.session.date = "2027-01-06".to_string();
        let mut proj = projection("squat", "squat");
        proj.high_fatigue_spinal = true;
        proj.spinal_cost = Some(2.0);
        out.volume
            .exercise_projection
            .insert("squat_a".to_string(), proj);
        out.history
            .e1rm_applicable
            .insert("squat_a".to_string(), true);
        out.history.continuity_sets = (1..=2)
            .map(|id| set(id, "s1", "squat_a", "2027-01-04"))
            .collect();
        prepare_volume(&mut out).unwrap();
        assert_eq!(out.trims.spinal.week, "2027-W01");
        assert_eq!(out.constraints.spinal.spent, out.trims.spinal.prior_cost);
        assert!(out.trims.spinal.prior_cost > 0.0);
        assert_eq!(out.trims.spinal.prior_mix.len(), 1);
        assert_eq!(out.trims.spinal.prior_mix[0].exposures, 1);
    }

    #[test]
    fn malformed_policy_and_rows_reject() {
        // A landmark outside the ledger keys.
        let mut out = doc();
        out.volume.policy.volume.landmarks.push(LandmarkPolicy {
            group: "nope".to_string(),
            mev: 1.0,
            mav_low: 1.0,
            mav_high: 2.0,
            mrv: 3.0,
        });
        assert!(prepare_volume(&mut out).is_err());

        // Dangling cancellation.
        let mut out = doc();
        out.volume.breaks.push(BreakRow {
            break_id: 2,
            starts_on: "2026-12-21".to_string(),
            ends_on: "2026-12-27".to_string(),
            cancels_break_id: Some(99),
        });
        assert!(prepare_volume(&mut out).is_err());

        // Constraint groups disagreeing with managed keys.
        let mut out = doc();
        out.constraints.volume.groups = vec![VolumeGroupConstraint {
            group: "core".to_string(),
            target_sets: 0.0,
            done_sets: 0.0,
        }];
        assert!(prepare_volume(&mut out).is_err());

        // MRV groups disagreeing with landmarks.
        let mut out = doc();
        out.trims.mrv.groups = vec![MrvGroupFact {
            group: "squat".to_string(),
            mrv: 99,
            prior_sets: 0,
        }];
        assert!(prepare_volume(&mut out).is_err());

        // Unregistered pattern a derivation needs the key for.
        let mut out = doc();
        out.volume.exercise_projection.insert(
            "mystery".to_string(),
            ExerciseProjection {
                label: "test".to_string(),
                pattern: Some("mystery_pattern".to_string()),
                volume_target_key: None,
                primary_muscles: Vec::new(),
                taxonomy_flags: Vec::new(),
                high_fatigue_spinal: false,
                spinal_cost: None,
            },
        );
        out.history.continuity_sets = vec![set(1, "s1", "mystery", "2027-01-04")];
        assert!(prepare_volume(&mut out).is_err());
    }

    #[test]
    fn indirect_credit_and_landmark_order_are_policy() {
        let mut out = doc();
        // Add a core landmark after squat; MRV order follows it.
        out.volume.policy.budget.weekly_target.push(GroupSets {
            group: "core".to_string(),
            sets: 6.0,
        });
        out.volume
            .policy
            .budget
            .weekly_target_effective
            .push(GroupSets {
                group: "core".to_string(),
                sets: 6.0,
            });
        out.volume.policy.volume.landmarks.push(LandmarkPolicy {
            group: "core".to_string(),
            mev: 3.0,
            mav_low: 4.0,
            mav_high: 9.0,
            mrv: 12.0,
        });
        out.volume.policy.volume.indirect_by_group = vec![IndirectCredit {
            group: "squat".to_string(),
            targets: vec![IndirectTarget {
                group: "core".to_string(),
                weight: 0.25,
            }],
        }];
        out.volume.policy.budget.indirect_by_group =
            out.volume.policy.volume.indirect_by_group.clone();
        out.volume.policy.volume.set_accounting = SetAccounting::Effective;
        out.volume.policy.budget.set_accounting = SetAccounting::Effective;
        out.trims.mrv.groups.push(MrvGroupFact {
            group: "core".to_string(),
            mrv: 12,
            prior_sets: 0,
        });
        out.constraints.volume.groups.push(VolumeGroupConstraint {
            group: "core".to_string(),
            target_sets: 0.0,
            done_sets: 0.0,
        });
        out.under_mev.enabled = true;
        out.history.continuity_sets = (1..=4)
            .map(|id| set(id, "s1", "squat_a", "2026-12-29"))
            .collect();
        prepare_volume(&mut out).unwrap();
        // Indirect-only core group is judged under effective
        // accounting: 4 x 0.25 / 1 observed week = 1.0 < MEV 3.
        let core = out
            .under_mev
            .groups
            .iter()
            .find(|group| group.group == "core")
            .expect("indirect-only group judged");
        assert_eq!(core.average_sets, 1.0);
        assert_eq!(core.status, LandmarkStatus::Under);
    }
}

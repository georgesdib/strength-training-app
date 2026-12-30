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
    BandFactor, ExposureGroupFact, ExposureSignal, GroupSets, HistorySet, IndirectCredit,
    LandmarkPolicy, LandmarkStatus, LedgerCoverage, ResolverInput, SetAccounting, UnderMevGroup,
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

/// One continuity set with its parsed date, the frame every
/// derivation filters. Continuity rows are working sets by
/// construction; a non-working row is malformed here, not a
/// set to silently skip.
struct FrameSet {
    set: HistorySet,
    date: Date,
}

fn frame(out: &ResolverInput) -> Result<Vec<FrameSet>, ResolveError> {
    let mut rows = Vec::with_capacity(out.history.continuity_sets.len());
    for set in &out.history.continuity_sets {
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

/// The ledger group a set counts toward, or `None` when the
/// exercise is unknown to the projection or carries no pattern
/// (such work is outside the ledger). An unregistered pattern
/// is malformed for a derivation that needs the key: grouping
/// it under an invented name would move volume silently.
fn ledger_group(out: &ResolverInput, exercise_id: &str) -> Result<Option<String>, ResolveError> {
    let Some(projection) = out.volume.exercise_projection.get(exercise_id) else {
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

#[allow(clippy::too_many_lines)] // one exhaustive policy/row validation table
#[allow(clippy::float_cmp)] // exact equality: one policy stated twice must agree bit-for-bit
fn validate_policy(out: &ResolverInput) -> Result<Date, ResolveError> {
    let day = parse_date(&out.session.date, "session")?;
    let volume = &out.volume;
    let policy = &volume.policy;
    let ledger = &policy.volume;

    let keys = ledger_keys(&policy.budget.weekly_target);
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
    validate_indirect(&policy.budget.indirect_by_group, "budget.indirect_by_group")?;

    for (name, targets) in [
        ("weekly_target", &policy.budget.weekly_target),
        (
            "weekly_target_effective",
            &policy.budget.weekly_target_effective,
        ),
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

    let exposure = &policy.exposure;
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

    for (exercise_id, cost) in &policy.spinal.costs {
        check_non_negative_finite(&format!("spinal.costs.{exercise_id}"), *cost)?;
    }
    let mut excluded = BTreeSet::new();
    for pattern in &policy.spinal.excluded_patterns {
        if pattern.is_empty() || !excluded.insert(pattern.as_str()) {
            return Err(invalid(format!(
                "volume policy spinal.excluded_patterns repeats or empties {pattern:?}"
            )));
        }
    }

    // Raw rows: identity and dates are extraction's contract.
    let mut break_ids = BTreeSet::new();
    for row in &volume.breaks {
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
    for row in &volume.breaks {
        if let Some(target) = row.cancels_break_id {
            if !break_ids.contains(&target) {
                return Err(invalid(format!(
                    "volume break {} cancels unknown break {target}",
                    row.break_id
                )));
            }
        }
    }
    for value in &volume.deload_applied_dates {
        parse_date(value, "deload_applied_dates")?;
    }
    for row in &volume.exemptions {
        parse_date(&row.effective_on, "exemptions.effective_on")?;
        if row.pattern.is_empty() {
            return Err(invalid("volume exemption pattern must not be empty"));
        }
    }
    for (exercise_id, projection) in &volume.exercise_projection {
        if exercise_id.is_empty() {
            return Err(invalid(
                "volume exercise_projection must not empty an exercise id",
            ));
        }
        if let Some(cost) = projection.spinal_cost {
            check_non_negative_finite(
                &format!("exercise_projection.{exercise_id}.spinal_cost"),
                cost,
            )?;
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

    // Supplied group orderings must state the policy they claim:
    // constraint groups are the managed keys, MRV groups the
    // landmarks with their truncated MRVs, in order.
    let constraint_groups: Vec<&str> = out
        .constraints
        .volume
        .groups
        .iter()
        .map(|group| group.group.as_str())
        .collect();
    let managed = managed_keys(&policy.budget.weekly_target, &ledger.landmarks);
    if managed.len() != landmark_groups.len() {
        return Err(invalid(
            "volume policy managed groups must be exactly the landmark groups",
        ));
    }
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

/// Weekly volume constraint: done sets this week and targets
/// after exemptions, per managed group, plus the total band.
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
fn derive_volume_constraint(
    out: &mut ResolverInput,
    frame: &[FrameSet],
    day: Date,
) -> Result<(), ResolveError> {
    let budget = &out.volume.policy.budget;
    let monday = day.monday();
    let sunday = monday.add_days(6);

    let keys = ledger_keys(&budget.weekly_target);
    let mut done: BTreeMap<&str, f64> = keys.iter().map(|key| (*key, 0.0)).collect();
    for row in frame {
        if row.date < monday || row.date > day {
            continue;
        }
        let Some(group) = ledger_group(out, &row.set.exercise_id)? else {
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
    for row in &out.volume.exemptions {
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
    let tolerance = out.constraints.volume.tolerance;
    let half_width = (tolerance * total).max(0.0);
    out.constraints.volume.band_low_total_sets = total - half_width;
    out.constraints.volume.band_high_total_sets = total + half_width;
    for group in &mut out.constraints.volume.groups {
        group.target_sets = round_places(effective[group.group.as_str()], 1);
        #[allow(clippy::cast_possible_truncation, clippy::cast_sign_loss)]
        {
            group.done_sets = done[group.group.as_str()].trunc();
        }
    }
    Ok(())
}

/// Declared-break reset weeks for the under-MEV window: ISO
/// week numbers (not year/week pairs — the landmark ledger's
/// labels are week numbers, and a window crossing a year
/// boundary keeps that reading) touched by an active break
/// inside the window, clipped to the window and the session
/// date. Cancellation rows are audit records, never intervals.
fn reset_weeks(out: &ResolverInput, day: Date, weeks: u32) -> BTreeSet<u32> {
    let start = day
        .monday()
        .add_days(-7 * i64::from(weeks.saturating_sub(1)));
    let cancelled: BTreeSet<u64> = out
        .volume
        .breaks
        .iter()
        .filter_map(|row| row.cancels_break_id)
        .collect();
    let mut resets = BTreeSet::new();
    for row in &out.volume.breaks {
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
fn blocked_groups(out: &ResolverInput) -> Result<BTreeMap<String, String>, ResolveError> {
    let ledger = &out.volume.policy.volume;
    let active: BTreeSet<&str> = out
        .settings
        .injury_preference
        .active_regions
        .iter()
        .map(String::as_str)
        .collect();
    let mut blocked: BTreeMap<String, String> = BTreeMap::new();
    let managed: BTreeSet<&str> =
        managed_keys(&out.volume.policy.budget.weekly_target, &ledger.landmarks)
            .into_iter()
            .collect();
    for region in &out.safety.injury_regions {
        if !active.contains(region.region.as_str()) {
            continue;
        }
        let direct = &region.direct;
        let mut covered_patterns: BTreeSet<&str> = BTreeSet::new();
        let mut keys: Vec<String> = Vec::new();
        for (exercise_id, projection) in &out.volume.exercise_projection {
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
            if let Some(key) = ledger_group(out, exercise_id)? {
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
    out: &mut ResolverInput,
    frame: &[FrameSet],
    day: Date,
) -> Result<(), ResolveError> {
    if !out.under_mev.enabled {
        out.under_mev.groups = Vec::new();
        return Ok(());
    }
    let ledger = out.volume.policy.volume.clone();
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
        let Some(projection) = out.volume.exercise_projection.get(&row.set.exercise_id) else {
            continue;
        };
        let Some(pattern) = &projection.pattern else {
            continue;
        };
        observed.insert(row.date.iso_week().1);
        let group = if pattern.is_empty() {
            String::new()
        } else {
            match ledger_group(out, &row.set.exercise_id)? {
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
        out.under_mev.groups = Vec::new();
        return Ok(());
    }
    let labels: Vec<u32> = match ledger.ledger_coverage {
        LedgerCoverage::Unknown => observed.iter().copied().collect(),
        LedgerCoverage::Complete => calendar_labels,
    };
    let resets = reset_weeks(out, day, weeks);
    let training_weeks = labels
        .iter()
        .filter(|week| observed.contains(week) && !resets.contains(week))
        .count();
    #[allow(clippy::cast_precision_loss)]
    let denominator = labels.len().max(1) as f64;

    let blocked = blocked_groups(out)?;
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
    out.under_mev.groups = derived;
    Ok(())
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
    out: &mut ResolverInput,
    frame: &[FrameSet],
    day: Date,
) -> Result<(), ResolveError> {
    let policy = out.volume.policy.exposure;
    let acute_start = day.add_days(-(i64::from(policy.acute_days) - 1));
    let chronic_end = acute_start.add_days(-1);
    let chronic_start = chronic_end.add_days(-(i64::from(policy.chronic_days) - 1));
    let load_start = chronic_start.add_days(-7);

    let hard = |row: &FrameSet| -> bool {
        row.set
            .rir
            .is_some_and(|rir| rir.is_finite() && rir <= f64::from(policy.effort_max_rir))
    };
    let group_of = |out: &ResolverInput, exercise_id: &str| -> Result<String, ResolveError> {
        Ok(ledger_group(out, exercise_id)?.unwrap_or_else(|| "unknown".to_string()))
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
        let group = group_of(out, &row.set.exercise_id)?;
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

    let cancelled: BTreeSet<u64> = out
        .volume
        .breaks
        .iter()
        .filter_map(|row| row.cancels_break_id)
        .collect();
    let break_in_window = out.volume.breaks.iter().any(|row| {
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
    let deload_in_window = out.volume.deload_applied_dates.iter().any(|value| {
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

    out.trims.exposure.signal = if abstain.is_empty() {
        signal_of(ratio)
    } else {
        ExposureSignal::Unknown
    };
    out.trims.exposure.ratio = ratio;
    out.trims.exposure.abstain = abstain;
    out.trims.exposure.groups = per_group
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
    Ok(())
}

/// MRV prior counts: working sets in the 7 days before the
/// session date (same-date work is what the plan replaces),
/// by ledger group, filled into the supplied landmark order.
fn derive_mrv(out: &mut ResolverInput, frame: &[FrameSet], day: Date) -> Result<(), ResolveError> {
    let start = day.add_days(-7);
    let mut counts: BTreeMap<String, u32> = BTreeMap::new();
    for row in frame {
        if row.date <= start || row.date >= day {
            continue;
        }
        if let Some(group) = ledger_group(out, &row.set.exercise_id)? {
            *counts.entry(group).or_insert(0) += 1;
        }
    }
    for group in &mut out.trims.mrv.groups {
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

/// Spinal week, prior cost/mix and spent: one derivation.
///
/// Prior exposures are this ISO week's working sets before the
/// session date, grouped by (session, exercise). An exposure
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
fn derive_spinal(out: &mut ResolverInput, frame: &[FrameSet], day: Date) {
    let monday = day.monday();
    // (session, exercise) -> (sets, intensity sum, intensity count, poisoned)
    let mut groups: BTreeMap<(&str, &str), (u32, f64, u32, bool)> = BTreeMap::new();
    for row in frame {
        if row.date < monday || row.date >= day {
            continue;
        }
        let entry = groups
            .entry((row.set.session_id.as_str(), row.set.exercise_id.as_str()))
            .or_insert((0, 0.0, 0, false));
        entry.0 += 1;
        if row.set.load_kg == Some(0.0) {
            continue;
        }
        let applicable = history::applicable(&out.history, &row.set.exercise_id);
        let e1rm = history::set_e1rm(&row.set, applicable, &out.history.e1rm_policy);
        match (row.set.load_kg, e1rm) {
            (Some(load), Some((kg, _))) if kg != 0.0 => {
                entry.1 += load / kg;
                entry.2 += 1;
            }
            _ => {
                entry.3 = true;
            }
        }
    }

    let spinal = &out.volume.policy.spinal;
    let mut prior_cost = 0.0;
    let mut mix: BTreeMap<&str, u32> = BTreeMap::new();
    for ((_session, exercise_id), (sets, intensity_sum, intensity_count, poisoned)) in &groups {
        let Some(projection) = out.volume.exercise_projection.get(*exercise_id) else {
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
            continue;
        };
        let intensity = if *poisoned || *intensity_count == 0 {
            None
        } else {
            Some(intensity_sum / f64::from(*intensity_count))
        };
        let factor = band_factor(Some(f64::from(*sets)), &out.constraints.spinal.set_factors)
            * band_factor(intensity, &out.constraints.spinal.intensity_factors);
        prior_cost += base * factor;
        *mix.entry(exercise_id).or_insert(0) += 1;
    }

    out.constraints.spinal.spent = prior_cost;
    out.trims.spinal.week = day.iso_week_label();
    out.trims.spinal.prior_cost = prior_cost;
    out.trims.spinal.prior_mix = mix
        .into_iter()
        .map(|(exercise_id, exposures)| crate::input::SpinalMixEntry {
            exercise_id: exercise_id.to_string(),
            exposures,
        })
        .collect();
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
    let day = validate_policy(out)?;
    let frame = frame(out)?;
    derive_volume_constraint(out, &frame, day)?;
    derive_under_mev(out, &frame, day)?;
    derive_exposure(out, &frame, day)?;
    derive_mrv(out, &frame, day)?;
    derive_spinal(out, &frame, day);
    Ok(())
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{
        BreakRow, ExemptionRow, ExerciseProjection, GroupSets, HistorySet, IndirectTarget,
        LandmarkPolicy, MrvGroupFact, VolumeGroupConstraint,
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

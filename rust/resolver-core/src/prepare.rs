//! Core derivation of policy facts from raw inputs (issue #98).
//!
//! The adapter supplies raw dated facts and resolved YAML policy. This pass
//! derives the session hinge day, block week, DUP plan/per-slot scheme,
//! competition window and top-set RIR, top-set eligibility facts, exposure
//! inputs and continuity anchors (schema v18, PR 1), and the safety facts:
//! injury/flare/back-flare state, suitability, constraint vetoes, pattern
//! disablement, injury exclusion/regions, the per-lift injury ceiling and
//! the per-candidate back-flare treatment (schema v19, PR 2), before the
//! existing selection pipeline runs.

use std::collections::{BTreeMap, BTreeSet};

use crate::dates::Date;
use crate::input::{
    BackFlareFacts, BackFlarePolicy, Candidate, CompetitionSettings, ConstraintSeverity,
    ContinuityAnchor, DupSlot, E1rmBasis, ExposureInputs, FlareOverride, FlarePolicy, FlareReading,
    FlareSeverity, LoadFactKind, ResolverInput, Role, SafetyInput, SlotInput, Suitability,
    SymptomRow, TopSetBlockers, TopSetConstraint, TopSetIntent, UndulationFacts, UndulationInput,
    MAX_FLARE_LEVEL,
};
use crate::loads::epley_denominator;
use crate::rir::WorkingRir;
use crate::ResolveError;

fn invalid(message: impl Into<String>) -> ResolveError {
    ResolveError::InvalidInput {
        message: message.into(),
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum CompetitionWindow {
    None,
    Peak,
    Taper,
}

pub(crate) fn competition_window(
    competition_date: Option<&str>,
    session_date: &str,
    settings: CompetitionSettings,
) -> CompetitionWindow {
    if !settings.override_enabled {
        return CompetitionWindow::None;
    }
    let Some(competition) = competition_date.and_then(Date::parse_prefix) else {
        return CompetitionWindow::None;
    };
    let Some(day) = Date::parse_prefix(session_date) else {
        return CompetitionWindow::None;
    };
    let days = competition.days_between(day);
    if days < 0 {
        CompetitionWindow::None
    } else if days <= i64::from(settings.taper_days) {
        CompetitionWindow::Taper
    } else if days <= i64::from(settings.peak_weeks) * 7 {
        CompetitionWindow::Peak
    } else {
        CompetitionWindow::None
    }
}

fn resolve_top_set_rir(
    scheme: Option<&str>,
    window: CompetitionWindow,
    constraint: &TopSetConstraint,
) -> Option<WorkingRir> {
    match window {
        CompetitionWindow::Taper => None,
        CompetitionWindow::Peak => WorkingRir::new(1),
        CompetitionWindow::None => {
            let raw = scheme
                .and_then(|name| constraint.rir_by_scheme.get(name))
                .copied()
                .unwrap_or(constraint.default_rir);
            // Python resolves max(1, configured); identify the off value first.
            let raw = WorkingRir::new(raw.get().max(1)).unwrap_or(WorkingRir::MAX);
            (raw <= constraint.fallback_above_rir).then_some(raw)
        }
    }
}

pub(crate) fn block_week(
    calendar: &crate::input::CalendarInput,
    session_date: &str,
) -> Option<u32> {
    let start = Date::parse_prefix(calendar.block_start_date.as_deref()?)?;
    let when = Date::parse_prefix(session_date)?;
    if when < start {
        return None;
    }
    let mut trained: BTreeSet<(i32, u32)> = BTreeSet::new();
    for value in calendar
        .session_dates
        .iter()
        .chain(calendar.measured_override_dates.iter())
    {
        if let Some(day) = Date::parse_prefix(value) {
            if day >= start && day <= when {
                trained.insert(day.iso_week());
            }
        }
    }
    let mut frozen: BTreeSet<(i32, u32)> = BTreeSet::new();
    for interval in &calendar.break_intervals {
        let (Some(mut day), Some(stop)) = (
            Date::parse_prefix(&interval.starts_on),
            Date::parse_prefix(&interval.ends_on),
        ) else {
            continue;
        };
        if stop < start || day > when {
            continue;
        }
        if day < start {
            day = start;
        }
        let end = if stop > when { when } else { stop };
        while day <= end {
            frozen.insert(day.iso_week());
            day = day.add_days(1);
        }
    }
    for week in frozen {
        trained.remove(&week);
    }
    let mut week = u32::try_from(trained.len()).unwrap_or(u32::MAX).max(1);
    if let Some(last) = calendar
        .last_session_date
        .as_deref()
        .and_then(Date::parse_prefix)
    {
        let gap = when.days_between(last);
        if gap >= i64::from(calendar.long_gap_days) {
            week = week.saturating_sub(1).max(1);
        }
    }
    Some(week)
}

fn scheme_applicable(
    undulation: &UndulationInput,
    name: &str,
    scheme: &crate::input::SchemePolicy,
    exercise_id: &str,
    essential: bool,
) -> bool {
    let override_allowed = name == undulation.maximal_hinge_scheme
        && undulation.maximal_hinge_allowed
        && undulation
            .maximal_hinge_exercise_ids
            .iter()
            .any(|id| id == exercise_id);
    if scheme.exclude.iter().any(|id| id == exercise_id) && !override_allowed {
        return false;
    }
    if undulation.main_only_schemes.iter().any(|item| item == name) {
        return essential;
    }
    true
}

fn build_dup_slot(
    undulation: &UndulationInput,
    slot: &SlotInput,
    planned_name: &str,
    window: CompetitionWindow,
    top_set: &TopSetConstraint,
) -> Result<DupSlot, ResolveError> {
    let fallback_name = if slot.essential {
        undulation.fallback_main.clone()
    } else {
        undulation.fallback_accessory.clone()
    };
    let mut name = planned_name.to_string();
    if undulation
        .main_only_schemes
        .iter()
        .any(|item| item == &name)
        && !slot.essential
    {
        name.clone_from(&fallback_name);
    }
    let scheme = undulation.schemes.get(&name).ok_or_else(|| {
        invalid(format!(
            "undulation plan names unknown scheme {name:?} (slot {})",
            slot.id
        ))
    })?;
    let fallback = undulation.schemes.get(&fallback_name).ok_or_else(|| {
        invalid(format!(
            "undulation fallback names unknown scheme {fallback_name:?} (slot {})",
            slot.id
        ))
    })?;
    let mut override_exercise_ids =
        if name == undulation.maximal_hinge_scheme && undulation.maximal_hinge_allowed {
            undulation.maximal_hinge_exercise_ids.clone()
        } else {
            Vec::new()
        };
    override_exercise_ids.sort();
    let warning_exercise_ids = if name == undulation.maximal_hinge_scheme && slot.essential {
        slot.candidates
            .iter()
            .filter(|candidate| {
                candidate.pattern.as_deref().is_some_and(|pattern| {
                    undulation
                        .hinge_warning_patterns
                        .iter()
                        .any(|item| item == pattern)
                }) && scheme_applicable(
                    undulation,
                    &name,
                    scheme,
                    &candidate.exercise_id,
                    slot.essential,
                )
            })
            .map(|candidate| candidate.exercise_id.clone())
            .collect()
    } else {
        Vec::new()
    };
    Ok(DupSlot {
        layer: if slot.essential {
            "main".to_string()
        } else {
            "accessory".to_string()
        },
        scheme_name: name.clone(),
        reps_low: scheme.reps_low,
        reps_high: scheme.reps_high,
        fallback_name: fallback_name.clone(),
        fallback_reps_low: fallback.reps_low,
        fallback_reps_high: fallback.reps_high,
        excluded_exercise_ids: scheme.exclude.clone(),
        override_exercise_ids,
        warning_exercise_ids,
        top_rir: resolve_top_set_rir(Some(&name), window, top_set),
        fallback_top_rir: resolve_top_set_rir(Some(&fallback_name), window, top_set),
    })
}

fn final_reps_low(power: bool, dup: Option<&DupSlot>, default: u32, exercise_id: &str) -> u32 {
    if power {
        return default;
    }
    let Some(dup) = dup else { return default };
    let excluded = dup.excluded_exercise_ids.iter().any(|id| id == exercise_id)
        && !dup.override_exercise_ids.iter().any(|id| id == exercise_id);
    if excluded {
        dup.fallback_reps_low
    } else {
        dup.reps_low
    }
}

pub(crate) fn continuity_anchor(
    session_date: &str,
    last_choice_date: Option<&str>,
    basis: Option<&E1rmBasis>,
) -> Option<ContinuityAnchor> {
    let last = Date::parse_prefix(last_choice_date?)?;
    let now = Date::parse_prefix(session_date)?;
    let gap = now.days_between(last).max(0);
    Some(ContinuityAnchor {
        gap_days: u32::try_from(gap).ok(),
        anchor_load_kg: None,
        anchor_e1rm_kg: basis.map(|value| value.kg),
    })
}

#[allow(clippy::too_many_arguments)]
fn prepare_candidate(
    candidate: &mut Candidate,
    is_main: bool,
    essential: bool,
    rir_low: Option<WorkingRir>,
    sets: u32,
    power: bool,
    dup: Option<&DupSlot>,
    default_reps_low: u32,
    session_date: &str,
) {
    candidate.exposure = if is_main {
        candidate.e1rm_basis.as_ref().map(|basis| {
            let reps_low = final_reps_low(power, dup, default_reps_low, &candidate.exercise_id);
            let intensity = rir_low.map(|rir| 1.0 / epley_denominator(reps_low, rir));
            ExposureInputs {
                intensity,
                e1rm_quality: Some(basis.quality),
                e1rm_age_days: basis.age_days,
            }
        })
    } else {
        None
    };
    let eligible_lift = candidate.primary_compound;
    let applies = is_main
        && eligible_lift
        && essential
        && rir_low.is_some()
        && sets >= 2
        && candidate.e1rm_basis.is_some()
        && candidate.loadable;
    candidate.top_set_would_apply = if is_main {
        Some(applies && candidate.load_fact.kind == LoadFactKind::E1rm)
    } else {
        None
    };
    candidate.top_set_lift_ineligible = is_main && !eligible_lift && essential && rir_low.is_some();
    candidate.continuity = continuity_anchor(
        session_date,
        candidate.last_choice_date.as_deref(),
        candidate.e1rm_basis.as_ref(),
    );
}

pub(crate) fn severity(level: u8, policy: &FlarePolicy) -> FlareSeverity {
    if level == 0 {
        FlareSeverity::None
    } else if level <= policy.mild_max_level {
        FlareSeverity::Mild
    } else {
        FlareSeverity::Full
    }
}

/// The symptom fields the latest-reading lookup reads. Implemented for the
/// full safety row and the narrow volume-only symptom row so both derivations
/// share the deduplication and known-as-of rules exactly.
pub(crate) trait SymptomLike {
    fn log_id(&self) -> u64;
    fn region(&self) -> &str;
    fn logged_on(&self) -> &str;
    fn recorded_on(&self) -> &str;
    fn timing(&self) -> &str;
}

impl SymptomLike for SymptomRow {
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

/// Latest symptom row for one region as of the session date.
///
/// The log is append-only, so a correction is a later row: the
/// latest row wins for each (date, timing), then the latest
/// surviving row is the state. `known_as_of` additionally
/// requires the row to have been recorded on or before the
/// session date — a reading entered later about an earlier
/// day was not knowledge available then. The dated back-flare
/// state reads the declared date alone.
pub(crate) fn latest_symptom<'a>(
    rows: &'a [SymptomRow],
    region: &str,
    session_date: Date,
    known_as_of: bool,
) -> Option<&'a SymptomRow> {
    latest_symptom_like(rows, region, session_date, known_as_of)
}

pub(crate) fn latest_symptom_like<'a, T: SymptomLike>(
    rows: &'a [T],
    region: &str,
    session_date: Date,
    known_as_of: bool,
) -> Option<&'a T> {
    let mut deduped: BTreeMap<(&str, &str), &T> = BTreeMap::new();
    for row in rows {
        if row.region().to_lowercase() != region {
            continue;
        }
        let Some(logged) = Date::parse_prefix(row.logged_on()) else {
            continue;
        };
        if logged > session_date {
            continue;
        }
        if known_as_of {
            let Some(recorded) = Date::parse_prefix(row.recorded_on()) else {
                continue;
            };
            if recorded > session_date {
                continue;
            }
        }
        let key = (row.logged_on(), row.timing());
        match deduped.get(&key) {
            Some(current) if current.log_id() >= row.log_id() => {}
            _ => {
                deduped.insert(key, row);
            }
        }
    }
    deduped
        .into_values()
        .max_by_key(|row| (row.logged_on(), row.log_id()))
}

#[allow(clippy::too_many_lines)] // one exhaustive safety-policy validation table
pub(crate) fn validate_safety(
    safety: &SafetyInput,
    session_date: &str,
) -> Result<Date, ResolveError> {
    let day = Date::parse_prefix(session_date).ok_or_else(|| {
        invalid(format!(
            "session.date {session_date:?} is not an ISO date; safety state cannot be derived"
        ))
    })?;
    let policy = &safety.flare_policy;
    if policy.back_region.is_empty()
        || policy.mild_max_level == 0
        || policy.full_min_level != policy.mild_max_level + 1
        || policy.full_min_level > MAX_FLARE_LEVEL
    {
        return Err(invalid(format!(
            "safety.flare_policy severity boundary is malformed (mild_max_level {}, full_min_level {}); \
             the boundary must split the symptom scale with no gap",
            policy.mild_max_level, policy.full_min_level
        )));
    }
    for (name, value) in [
        ("direct", safety.load_ceiling.direct),
        ("indirect", safety.load_ceiling.indirect),
    ] {
        if !value.is_finite() || value <= 0.0 || value > 1.0 {
            return Err(invalid(format!(
                "safety.load_ceiling.{name} must be in (0, 1], got {value}"
            )));
        }
    }
    let mut regions: BTreeSet<&str> = BTreeSet::new();
    for region in &safety.injury_regions {
        if region.region.is_empty() || !regions.insert(region.region.as_str()) {
            return Err(invalid(format!(
                "safety.injury_regions has an empty or duplicate region {:?}",
                region.region
            )));
        }
        if region.max_entry_age_days == 0 {
            return Err(invalid(format!(
                "safety.injury_regions.{} max_entry_age_days must be positive",
                region.region
            )));
        }
    }
    if !regions.contains(policy.back_region.as_str()) {
        return Err(invalid(format!(
            "safety.flare_policy.back_region {:?} is not a configured injury region",
            policy.back_region
        )));
    }
    let mut log_ids: BTreeSet<u64> = BTreeSet::new();
    for row in &safety.symptom_rows {
        if !log_ids.insert(row.log_id) {
            return Err(invalid(format!(
                "safety.symptom_rows has duplicate log_id {}",
                row.log_id
            )));
        }
        if row.level > MAX_FLARE_LEVEL {
            return Err(invalid(format!(
                "safety.symptom_rows log_id {} level {} is off the symptom scale",
                row.log_id, row.level
            )));
        }
        if Date::parse_prefix(&row.logged_on).is_none()
            || Date::parse_prefix(&row.recorded_on).is_none()
        {
            return Err(invalid(format!(
                "safety.symptom_rows log_id {} has a malformed logged_on/recorded_on date",
                row.log_id
            )));
        }
    }
    let mut ratings: BTreeSet<(&str, &str)> = BTreeSet::new();
    for row in &safety.suitability_rows {
        if Date::parse_prefix(&row.rated_on).is_none() {
            return Err(invalid(format!(
                "safety.suitability_rows for {:?} has a malformed rated_on date",
                row.exercise_id
            )));
        }
        if !ratings.insert((row.exercise_id.as_str(), row.rated_on.as_str())) {
            return Err(invalid(format!(
                "safety.suitability_rows has duplicate ratings for {:?} on {}",
                row.exercise_id, row.rated_on
            )));
        }
    }
    let mut constraint_ids: BTreeSet<u64> = BTreeSet::new();
    let mut successors: BTreeSet<u64> = BTreeSet::new();
    for row in &safety.constraint_rows {
        if !constraint_ids.insert(row.constraint_id) {
            return Err(invalid(format!(
                "safety.constraint_rows has duplicate constraint_id {}",
                row.constraint_id
            )));
        }
        if let Some(parent) = row.supersedes_constraint_id {
            if !successors.insert(parent) {
                return Err(invalid(format!(
                    "safety.constraint_rows constraint {parent} has more than one successor"
                )));
            }
        }
        for (name, value) in [
            ("since", row.since.as_deref()),
            ("settled_on", row.settled_on.as_deref()),
            ("recorded_on", Some(row.recorded_on.as_str())),
        ] {
            if let Some(value) = value {
                if Date::parse_prefix(value).is_none() {
                    return Err(invalid(format!(
                        "safety.constraint_rows constraint {} has a malformed {name} date",
                        row.constraint_id
                    )));
                }
            }
        }
    }
    Ok(day)
}

/// The session-level safety state derived once from the raw
/// rows: active injury regions, the latest suitability rating
/// per exercise, the constraints in force and whether a dated
/// back flare is live. Per-candidate facts are applied from
/// this state by [`SafetyDerivation::apply`], so the plan pools
/// and the load catalogue (issue #137) derive identical safety
/// facts through one implementation.
pub(crate) struct SafetyDerivation {
    active: Vec<(crate::input::InjuryRegionPolicy, FlareSeverity)>,
    suitability: BTreeMap<String, Suitability>,
    in_force: Vec<crate::input::ConstraintRow>,
    dated_flare: bool,
}

impl SafetyDerivation {
    /// Active region ids in configured order (injury preference).
    pub(crate) fn active_region_ids(&self) -> Vec<String> {
        self.active
            .iter()
            .map(|(region, _)| region.region.clone())
            .collect()
    }

    /// Derive one candidate's safety facts in one slot shape:
    /// suitability, constraint veto, pattern disablement,
    /// injury exclusion/regions, the per-lift injury ceiling
    /// and the back-flare treatment for the shape's
    /// essentiality and power classification.
    pub(crate) fn apply(
        &self,
        safety: &SafetyInput,
        candidate: &mut Candidate,
        essential: bool,
        slot_power: bool,
        flare_override: Option<FlareOverride>,
    ) {
        candidate.suitability = self
            .suitability
            .get(candidate.exercise_id.as_str())
            .copied();
        let veto = self.in_force.iter().find(|row| {
            row.severity == ConstraintSeverity::HardExclude
                && (row
                    .forbidden_exercises
                    .iter()
                    .any(|id| id == &candidate.exercise_id)
                    || candidate.pattern.as_ref().is_some_and(|pattern| {
                        row.forbidden_patterns.iter().any(|item| item == pattern)
                    }))
        });
        candidate.vetoed = veto.is_some();
        candidate.veto_reason = veto.map(|row| {
            format!(
                "hard_exclude constraint {} ({} {})",
                row.constraint_id, row.kind, row.region
            )
        });
        candidate.pattern_disabled = match &candidate.pattern {
            None => true,
            Some(pattern) => safety
                .patterns
                .get(pattern)
                .is_none_or(|entry| !entry.enabled),
        };
        candidate.injury_excluded = self.active.iter().any(|(region, level)| {
            region.irritants.matches(candidate)
                || match level {
                    FlareSeverity::Mild => region.direct.matches(candidate),
                    _ => region.direct.matches(candidate) || region.indirect.matches(candidate),
                }
        });
        let mut regions: Vec<String> = self
            .active
            .iter()
            .filter(|(region, _)| {
                region.direct.matches(candidate) || region.indirect.matches(candidate)
            })
            .map(|(region, _)| region.region.clone())
            .collect();
        regions.sort();
        candidate.injury_regions = regions;
        let mut ceiling = 1.0_f64;
        for (region, _) in &self.active {
            if region.region == safety.flare_policy.back_region {
                continue;
            }
            if region.direct.matches(candidate) {
                ceiling = ceiling.min(safety.load_ceiling.direct);
            } else if region.indirect.matches(candidate) {
                ceiling = ceiling.min(safety.load_ceiling.indirect);
            }
        }
        candidate.load_adjustment.injury_ceiling = ceiling;
        let power_exercise = slot_power
            || candidate.pattern.as_ref().is_some_and(|pattern| {
                safety
                    .patterns
                    .get(pattern)
                    .is_some_and(|entry| entry.power)
            });
        candidate.back_flare_policy = if !self.dated_flare || power_exercise {
            BackFlarePolicy::None
        } else if flare_override == Some(FlareOverride::ErectorDose) || candidate.direct_erector {
            BackFlarePolicy::Dose
        } else if flare_override == Some(FlareOverride::HoldEffort)
            || essential
            || candidate
                .taxonomy_flags
                .iter()
                .any(|flag| flag == "high_fatigue_spinal")
        {
            BackFlarePolicy::Hold
        } else {
            BackFlarePolicy::None
        };
    }
}

/// Suitability is the latest rating on or before the date, with
/// supplied defaults for absent flags.
pub(crate) fn latest_ratings(
    rows: &[crate::input::SuitabilityRow],
    defaults: Suitability,
    session_date: &str,
) -> BTreeMap<String, Suitability> {
    let mut suitability: BTreeMap<String, Suitability> = BTreeMap::new();
    let mut rated_on: BTreeMap<&str, &str> = BTreeMap::new();
    for row in rows {
        if row.rated_on.as_str() > session_date {
            continue;
        }
        if rated_on
            .get(row.exercise_id.as_str())
            .is_some_and(|current| *current >= row.rated_on.as_str())
        {
            continue;
        }
        rated_on.insert(row.exercise_id.as_str(), row.rated_on.as_str());
        suitability.insert(
            row.exercise_id.clone(),
            Suitability {
                can_do: row.can_do.unwrap_or(defaults.can_do),
                will_do: row.will_do.unwrap_or(defaults.will_do),
                feels_bad: row.feels_bad.unwrap_or(defaults.feels_bad),
            },
        );
    }
    suitability
}

/// The constraints in force on the date, lowest id first so the
/// recorded veto reason is deterministic.
pub(crate) fn constraints_in_force(
    rows: &[crate::input::ConstraintRow],
    session_date: &str,
) -> Vec<crate::input::ConstraintRow> {
    let successor_start: BTreeMap<u64, String> = rows
        .iter()
        .filter_map(|row| {
            row.supersedes_constraint_id
                .map(|parent| (parent, constraint_start(row)))
        })
        .collect();
    let mut in_force: Vec<crate::input::ConstraintRow> = rows
        .iter()
        .filter(|row| {
            if row.retired {
                return false;
            }
            if constraint_start(row).as_str() > session_date {
                return false;
            }
            let mut end: Option<&str> = row.settled_on.as_deref();
            if let Some(successor) = successor_start.get(&row.constraint_id) {
                end = Some(match end {
                    Some(current) if current <= successor.as_str() => current,
                    _ => successor.as_str(),
                });
            }
            end.is_none_or(|end| session_date < end)
        })
        .cloned()
        .collect();
    in_force.sort_by_key(|row| row.constraint_id);
    in_force
}

/// Derive the session safety state from the raw rows and
/// resolved policy (schema v19, issue #98 PR 2), returning it
/// with the modifier flare reading and the dated back-flare
/// facts the session carries.
///
/// Injury state: a region is active when its latest
/// known-as-of reading is a flare no older than the region's
/// entry-age limit; older or settled readings are not active
/// (monitoring/review evidence is a display concern, not a
/// prescription input). Suitability is the latest rating on or
/// before the date with supplied defaults for absent flags. A
/// hard-exclude constraint in force on the date vetoes by
/// exercise or pattern; supersession and retirement chains
/// resolve on declared dates. The modifier flare is the latest
/// known-as-of back reading; the back-flare state and
/// per-candidate treatment read the latest dated back reading.
#[allow(clippy::too_many_lines)] // one linear safety derivation, kept in reading order
pub(crate) fn safety_derivation(
    safety: &SafetyInput,
    session_date: &str,
) -> Result<
    (
        SafetyDerivation,
        Option<FlareReading>,
        Option<BackFlareFacts>,
    ),
    ResolveError,
> {
    let day = validate_safety(safety, session_date)?;
    let policy = &safety.flare_policy;

    // Active regions, in configured order, with their severity.
    let mut active: Vec<(crate::input::InjuryRegionPolicy, FlareSeverity)> = Vec::new();
    for region in &safety.injury_regions {
        if !region.signal_enabled {
            continue;
        }
        let Some(latest) = latest_symptom(&safety.symptom_rows, &region.region, day, true) else {
            continue;
        };
        let logged = Date::parse_prefix(&latest.logged_on).expect("validated above");
        if latest.level > 0 && day.days_between(logged) <= i64::from(region.max_entry_age_days) {
            active.push((region.clone(), severity(latest.level, policy)));
        }
    }

    // Modifier flare: latest known-as-of back reading.
    let modifier_flare =
        latest_symptom(&safety.symptom_rows, &policy.back_region, day, true).map(|row| {
            FlareReading {
                level: row.level,
                severity: severity(row.level, policy),
            }
        });

    // Back-flare state: latest dated back reading.
    let dated_back = latest_symptom(&safety.symptom_rows, &policy.back_region, day, false);
    let dated_flare = dated_back.is_some_and(|row| row.level > 0);
    let back_flare = dated_back
        .filter(|row| row.level > 0)
        .map(|row| BackFlareFacts {
            level: row.level,
            severity: severity(row.level, policy),
            on: Some(row.logged_on.clone()),
            erector_sets: policy.erector_sets,
            erector_dose: policy.erector_dose,
        });

    let suitability = latest_ratings(
        &safety.suitability_rows,
        safety.suitability_defaults,
        session_date,
    );
    let in_force = constraints_in_force(&safety.constraint_rows, session_date);

    Ok((
        SafetyDerivation {
            active,
            suitability,
            in_force,
            dated_flare,
        },
        modifier_flare,
        back_flare,
    ))
}

fn prepare_safety(out: &mut ResolverInput) -> Result<(), ResolveError> {
    let safety = out.safety.clone();
    let (derivation, modifier_flare, back_flare) = safety_derivation(&safety, &out.session.date)?;
    out.settings.injury_preference.active_regions = derivation.active_region_ids();
    out.modifiers.flare = modifier_flare;
    out.back_flare = back_flare;
    for slot in &mut out.slots {
        let essential = slot.essential;
        let slot_power = slot.scheme.power;
        let flare_override = slot.flare_override;
        for candidate in &mut slot.candidates {
            derivation.apply(&safety, candidate, essential, slot_power, flare_override);
        }
    }
    Ok(())
}

fn constraint_start(row: &crate::input::ConstraintRow) -> String {
    if row.retired {
        row.recorded_on.clone()
    } else {
        row.since
            .clone()
            .unwrap_or_else(|| "0000-01-01".to_string())
    }
}

/// MOD-ILL-001: a recovery session is the minimum shape without a top set.
fn prepare_illness_recovery(out: &mut ResolverInput) {
    let Some(recovery) = out.session_fit.illness_recovery else {
        return;
    };
    out.constraints.top_set.intent = TopSetIntent::Off;
    let default_target = out.session_fit.config.default_target_minutes;
    let minimum = &mut out.session_fit.minimum;
    // An accessory-only request is already its own minimum shape.
    if minimum.accessories_only {
        return;
    }
    minimum.target_minutes = recovery
        .target_minutes
        .or(minimum.target_minutes)
        .or(Some(default_target));
    minimum.requested = true;
    minimum.include_main = false;
}

/// Derive every core-owned fact from the raw document
/// (schema v23: PR 1 selection, PR 2 safety, PR 3 history,
/// PR 4 volume-history and PR 5 deload facts).
///
/// # Errors
/// [`ResolveError::InvalidInput`] when a required raw fact or configured
/// scheme is missing or malformed.
pub fn prepare(input: &ResolverInput) -> Result<ResolverInput, ResolveError> {
    let mut out = input.clone();
    // First: every later derivation sees the session's real slots.
    crate::accessory_shape::prepare_accessory_shape(&mut out)?;
    prepare_illness_recovery(&mut out);
    crate::history::prepare_history(&mut out)?;
    prepare_safety(&mut out)?;
    // Volume history after safety: blocked under-MEV groups read
    // the derived active injury regions (schema v22, PR 4).
    crate::volume_history::prepare_volume(&mut out)?;
    // Deload after safety/history/volume: the triggers read
    // symptom rows, continuity sets and the taxonomy projection
    // (schema v23, PR 5).
    crate::deload::prepare_deload(&mut out)?;
    out.session.hinge_day = *out
        .session
        .hinge_day_by_type
        .get(&out.session.session_type)
        .ok_or_else(|| {
            invalid(format!(
                "session_type {:?} is missing from session.hinge_day_by_type",
                out.session.session_type
            ))
        })?;

    let window = competition_window(
        out.calendar.competition_date.as_deref(),
        &out.session.date,
        out.settings.competition,
    );
    out.constraints.top_set.blockers = TopSetBlockers {
        taper: window == CompetitionWindow::Taper,
    };
    out.constraints.top_set.top_rir = resolve_top_set_rir(None, window, &out.constraints.top_set);

    let block_week = block_week(&out.calendar, &out.session.date);
    let mut resolved_plan: Option<(u32, Vec<crate::input::UndulationLayer>)> = None;
    if out.undulation.enabled {
        if let Some(week) = block_week {
            let cycle_weeks = out.undulation.cycle_weeks;
            if cycle_weeks > 0 {
                let cycle_week = ((week - 1) % cycle_weeks) + 1;
                if let Some(config_week) = out
                    .undulation
                    .weeks
                    .iter()
                    .find(|entry| entry.week == cycle_week)
                {
                    if !config_week.plan.is_empty() {
                        resolved_plan = Some((cycle_week, config_week.plan.clone()));
                    }
                }
            }
        }
    }
    out.resolved_undulation = resolved_plan
        .as_ref()
        .map(|(cycle_week, plan)| UndulationFacts {
            cycle_week: *cycle_week,
            plan: plan.clone(),
        });

    let undulation = out.undulation.clone();
    let top_set = out.constraints.top_set.clone();
    for slot in &mut out.slots {
        slot.dup = None;
        if let Some((_, plan)) = &resolved_plan {
            if !slot.scheme.power {
                let layer = if slot.essential { "main" } else { "accessory" };
                if let Some(entry) = plan.iter().find(|layer_plan| layer_plan.layer == layer) {
                    let built =
                        build_dup_slot(&undulation, slot, &entry.scheme_name, window, &top_set)?;
                    slot.dup = Some(built);
                }
            }
        }
        let is_main = slot.role == Role::Main && slot.allow_top_set;
        let essential = slot.essential;
        let rir_low = slot.scheme.rir_low;
        let sets = slot.scheme.sets;
        let power = slot.scheme.power;
        let default_reps_low = slot.scheme.reps_low;
        let dup = slot.dup.clone();
        for candidate in &mut slot.candidates {
            prepare_candidate(
                candidate,
                is_main,
                essential,
                rir_low,
                sets,
                power,
                dup.as_ref(),
                default_reps_low,
                &out.session.date,
            );
        }
    }
    Ok(out)
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{
        BreakIntervalInput, CalendarInput, SchemePolicy, UndulationLayer, UndulationWeek,
    };
    use crate::test_support::{candidate, input};

    fn undulation() -> UndulationInput {
        let mut schemes = std::collections::BTreeMap::new();
        schemes.insert(
            "maximal".to_string(),
            SchemePolicy {
                reps_low: 1,
                reps_high: 3,
                exclude: vec!["rdl".to_string(), "trap_bar_deadlift".to_string()],
            },
        );
        schemes.insert(
            "strength".to_string(),
            SchemePolicy {
                reps_low: 3,
                reps_high: 5,
                exclude: Vec::new(),
            },
        );
        schemes.insert(
            "accessory".to_string(),
            SchemePolicy {
                reps_low: 8,
                reps_high: 12,
                exclude: Vec::new(),
            },
        );
        UndulationInput {
            enabled: true,
            cycle_weeks: 4,
            weeks: vec![UndulationWeek {
                week: 1,
                plan: vec![
                    UndulationLayer {
                        layer: "main".to_string(),
                        scheme_name: "maximal".to_string(),
                    },
                    UndulationLayer {
                        layer: "accessory".to_string(),
                        scheme_name: "accessory".to_string(),
                    },
                ],
            }],
            schemes,
            main_only_schemes: vec!["maximal".to_string(), "strength".to_string()],
            fallback_main: "strength".to_string(),
            fallback_accessory: "accessory".to_string(),
            maximal_hinge_scheme: "maximal".to_string(),
            maximal_hinge_allowed: true,
            maximal_hinge_exercise_ids: vec!["trap_bar_deadlift".to_string()],
            hinge_warning_patterns: vec!["hinge".to_string()],
        }
    }

    fn calendar() -> CalendarInput {
        CalendarInput {
            block_start_date: Some("2027-01-04".to_string()),
            last_session_date: None,
            session_dates: vec!["2027-01-04".to_string()],
            measured_override_dates: Vec::new(),
            break_intervals: Vec::<BreakIntervalInput>::new(),
            competition_date: None,
            long_gap_days: 56,
        }
    }

    #[test]
    fn derives_hinge_day_and_duplicate_block_week() {
        let mut doc = input();
        doc.undulation = undulation();
        doc.calendar = calendar();
        doc.session.hinge_day_by_type = std::collections::BTreeMap::from([
            ("squat".to_string(), false),
            ("hinge".to_string(), true),
        ]);
        doc.session.session_type = "hinge".to_string();
        let prepared = prepare(&doc).unwrap();
        assert!(prepared.session.hinge_day);
        assert_eq!(prepared.resolved_undulation.unwrap().cycle_week, 1);
    }

    #[test]
    fn derives_exposure_and_top_set_facts_for_main_candidate() {
        let mut doc = input();
        doc.undulation = undulation();
        doc.calendar = calendar();
        doc.session.hinge_day_by_type =
            std::collections::BTreeMap::from([("squat".to_string(), false)]);
        let mut candidate = candidate("a", "squat");
        candidate.primary_compound = true;
        doc.slots[0].candidates = vec![candidate];
        // The basis arrives as a raw override row (schema v21);
        // prepare derives basis and load fact from it.
        doc.history.overrides.push(crate::input::E1rmOverrideRow {
            override_id: 1,
            exercise_id: "a".to_string(),
            e1rm_kg: 200.0,
            effective_from: "2027-01-04".to_string(),
            expires_on: None,
            created_at: "2027-01-04".to_string(),
        });
        let prepared = prepare(&doc).unwrap();
        let prepared_candidate = &prepared.slots[0].candidates[0];
        assert!(prepared_candidate.top_set_would_apply.unwrap());
        assert_eq!(
            prepared_candidate.exposure.as_ref().unwrap().e1rm_quality,
            Some(crate::input::E1rmQuality::Ok)
        );
        assert!(prepared.slots[0].dup.is_some());
    }

    // --- Safety derivation (schema v19, issue #98 PR 2) ---

    fn symptom(log_id: u64, region: &str, logged: &str, recorded: &str, level: u8) -> SymptomRow {
        SymptomRow {
            log_id,
            region: region.to_string(),
            logged_on: logged.to_string(),
            recorded_on: recorded.to_string(),
            timing: "morning".to_string(),
            level,
            attributed_session_id: None,
            attributed_exercise_id: None,
            attribution_confidence: None,
        }
    }

    fn region(
        name: &str,
        direct: Vec<String>,
        indirect: Vec<String>,
        irritants: Vec<String>,
    ) -> crate::input::InjuryRegionPolicy {
        fn link(exercises: Vec<String>) -> crate::input::ExerciseLink {
            crate::input::ExerciseLink {
                patterns: Vec::new(),
                muscles: Vec::new(),
                flags: Vec::new(),
                exercises,
            }
        }
        crate::input::InjuryRegionPolicy {
            region: name.to_string(),
            label: name.to_string(),
            signal_enabled: true,
            deload_enabled: true,
            attribution_scope_enabled: true,
            min_session_load: 2,
            max_entry_age_days: 14,
            direct: link(direct),
            indirect: link(indirect),
            irritants: link(irritants),
        }
    }

    #[test]
    fn safety_derives_active_injury_exclusion_regions_and_ceiling() {
        let mut doc = input();
        // Mild shoulder flare: direct link and irritant excluded,
        // indirect link kept but ceiling-capped at the indirect
        // value; the direct lift carries the direct ceiling too.
        doc.safety
            .symptom_rows
            .push(symptom(2, "shoulder", "2027-01-03", "2027-01-03", 1));
        doc.safety.injury_regions.push(region(
            "shoulder",
            vec!["a".to_string()],
            vec!["b".to_string()],
            Vec::new(),
        ));
        let prepared = prepare(&doc).unwrap();
        let (a, b) = (
            &prepared.slots[0].candidates[0],
            &prepared.slots[0].candidates[1],
        );
        assert!(a.injury_excluded);
        assert!(!b.injury_excluded);
        assert_eq!(a.injury_regions, vec!["shoulder".to_string()]);
        assert_eq!(b.injury_regions, vec!["shoulder".to_string()]);
        assert!((a.load_adjustment.injury_ceiling - 0.5).abs() < 1e-9);
        assert!((b.load_adjustment.injury_ceiling - 0.6).abs() < 1e-9);
        assert_eq!(
            prepared.settings.injury_preference.active_regions,
            vec!["shoulder".to_string()]
        );

        // Full flare excludes the indirect link as well.
        doc.safety.symptom_rows[1].level = 2;
        let prepared = prepare(&doc).unwrap();
        assert!(prepared.slots[0].candidates[1].injury_excluded);

        // A stale reading (older than the entry-age limit) is
        // not an active state: nothing excluded or capped.
        doc.safety.symptom_rows[1].logged_on = "2026-12-01".to_string();
        doc.safety.symptom_rows[1].recorded_on = "2026-12-01".to_string();
        let prepared = prepare(&doc).unwrap();
        assert!(!prepared.slots[0].candidates[0].injury_excluded);
        assert!(prepared
            .settings
            .injury_preference
            .active_regions
            .is_empty());
        assert!(
            (prepared.slots[0].candidates[0]
                .load_adjustment
                .injury_ceiling
                - 1.0)
                .abs()
                < 1e-9
        );
    }

    #[test]
    fn ceiling_skips_the_configured_back_flare_region() {
        let mut doc = input();
        // Moving policy.back_flare to the shoulder makes the generic
        // ceiling skip that region; the same shoulder links are capped
        // in the test above while the back region is still the low back.
        doc.safety.flare_policy.back_region = "shoulder".to_string();
        doc.safety
            .symptom_rows
            .push(symptom(2, "shoulder", "2027-01-03", "2027-01-03", 1));
        doc.safety.injury_regions.push(region(
            "shoulder",
            vec!["a".to_string()],
            vec!["b".to_string()],
            Vec::new(),
        ));
        let prepared = prepare(&doc).unwrap();
        for candidate in &prepared.slots[0].candidates {
            assert!(
                (candidate.load_adjustment.injury_ceiling - 1.0).abs() < 1e-9,
                "back-flare region should not receive the generic ceiling"
            );
        }
    }

    #[test]
    fn safety_known_as_of_and_dated_back_state_differ() {
        let mut doc = input();
        // Back flare declared before the session but recorded
        // after it: the dated back-flare state sees it, the
        // known-as-of modifier flare and injury state do not.
        doc.safety.symptom_rows = vec![symptom(1, "low_back", "2027-01-02", "2027-01-05", 2)];
        let prepared = prepare(&doc).unwrap();
        assert!(prepared.modifiers.flare.is_none());
        let back = prepared.back_flare.expect("dated flare present");
        assert_eq!(back.level, 2);
        assert_eq!(back.severity, FlareSeverity::Full);
        assert_eq!(back.on.as_deref(), Some("2027-01-02"));
        assert!(prepared
            .settings
            .injury_preference
            .active_regions
            .is_empty());

        // Recorded in time, the modifier flare is the same
        // reading with derived severity; a later settled row
        // clears both states.
        doc.safety.symptom_rows[0].recorded_on = "2027-01-02".to_string();
        let prepared = prepare(&doc).unwrap();
        assert_eq!(
            prepared.modifiers.flare.map(|flare| flare.severity),
            Some(FlareSeverity::Full)
        );
        doc.safety
            .symptom_rows
            .push(symptom(2, "low_back", "2027-01-03", "2027-01-03", 0));
        let prepared = prepare(&doc).unwrap();
        assert!(prepared.back_flare.is_none());
        assert_eq!(
            prepared.modifiers.flare.map(|flare| flare.severity),
            Some(FlareSeverity::None)
        );
    }

    #[test]
    fn safety_suitability_latest_rating_and_defaults() {
        let mut doc = input();
        doc.safety.suitability_rows = vec![
            crate::input::SuitabilityRow {
                exercise_id: "a".to_string(),
                rated_on: "2026-12-01".to_string(),
                can_do: Some(false),
                will_do: None,
                feels_bad: None,
            },
            crate::input::SuitabilityRow {
                exercise_id: "a".to_string(),
                rated_on: "2027-01-02".to_string(),
                can_do: None,
                will_do: Some(false),
                feels_bad: None,
            },
        ];
        let prepared = prepare(&doc).unwrap();
        let rating = prepared.slots[0].candidates[0].suitability.expect("rated");
        assert!(rating.can_do, "absent flag takes the supplied default");
        assert!(!rating.will_do);
        assert!(!rating.feels_bad);
        assert!(
            prepared.slots[0].candidates[1].suitability.is_none(),
            "no row is unrated, distinct from every rating"
        );
    }

    #[test]
    fn safety_constraint_chains_resolve_on_declared_dates() {
        fn constraint(
            id: u64,
            supersedes: Option<u64>,
            retired: bool,
            since: Option<&str>,
            settled: Option<&str>,
            recorded: &str,
        ) -> crate::input::ConstraintRow {
            crate::input::ConstraintRow {
                constraint_id: id,
                supersedes_constraint_id: supersedes,
                retired,
                kind: "injury".to_string(),
                region: "shoulder".to_string(),
                severity: ConstraintSeverity::HardExclude,
                forbidden_exercises: vec!["a".to_string()],
                forbidden_patterns: Vec::new(),
                since: since.map(str::to_string),
                settled_on: settled.map(str::to_string),
                recorded_on: recorded.to_string(),
            }
        }
        let mut doc = input();
        // Settled before the session: not in force.
        doc.safety.constraint_rows = vec![constraint(
            1,
            None,
            false,
            Some("2026-12-01"),
            Some("2027-01-01"),
            "2026-12-01",
        )];
        assert!(!prepare(&doc).unwrap().slots[0].candidates[0].vetoed);
        // Successor declared for after the session does not end
        // its predecessor early.
        doc.safety.constraint_rows = vec![
            constraint(1, None, false, Some("2026-12-01"), None, "2026-12-01"),
            constraint(2, Some(1), false, Some("2027-02-01"), None, "2027-01-02"),
        ];
        let prepared = prepare(&doc).unwrap();
        assert!(prepared.slots[0].candidates[0].vetoed);
        assert_eq!(
            prepared.slots[0].candidates[0].veto_reason.as_deref(),
            Some("hard_exclude constraint 1 (injury shoulder)")
        );
        // A retirement tombstone ends the chain from the day it
        // was recorded.
        doc.safety.constraint_rows = vec![
            constraint(1, None, false, Some("2026-12-01"), None, "2026-12-01"),
            constraint(2, Some(1), true, None, None, "2027-01-03"),
        ];
        assert!(!prepare(&doc).unwrap().slots[0].candidates[0].vetoed);
        // Caution records never veto.
        doc.safety.constraint_rows = vec![constraint(
            1,
            None,
            false,
            Some("2026-12-01"),
            None,
            "2026-12-01",
        )];
        doc.safety.constraint_rows[0].severity = ConstraintSeverity::Caution;
        assert!(!prepare(&doc).unwrap().slots[0].candidates[0].vetoed);
    }

    #[test]
    fn safety_pattern_disablement_and_back_flare_policy() {
        let mut doc = input();
        doc.safety.symptom_rows = vec![symptom(1, "low_back", "2027-01-03", "2027-01-03", 1)];
        // Essential main slot: hold. Direct-erector candidate:
        // dose wins over the essential hold.
        doc.slots[0].candidates[1].direct_erector = true;
        let prepared = prepare(&doc).unwrap();
        assert_eq!(
            prepared.slots[0].candidates[0].back_flare_policy,
            BackFlarePolicy::Hold
        );
        assert_eq!(
            prepared.slots[0].candidates[1].back_flare_policy,
            BackFlarePolicy::Dose
        );
        // Power classification exempts the slot entirely.
        doc.safety.patterns.get_mut("squat").unwrap().power = true;
        let prepared = prepare(&doc).unwrap();
        assert_eq!(
            prepared.slots[0].candidates[0].back_flare_policy,
            BackFlarePolicy::None
        );
        // Disabled and unknown patterns fail closed.
        doc.safety.patterns.get_mut("squat").unwrap().enabled = false;
        assert!(prepare(&doc).unwrap().slots[0].candidates[0].pattern_disabled);
        doc.safety.patterns.clear();
        assert!(prepare(&doc).unwrap().slots[0].candidates[0].pattern_disabled);
    }

    #[test]
    fn safety_malformed_policy_and_rows_fail_fast() {
        let mut doc = input();
        doc.safety.flare_policy.full_min_level = 3;
        assert_eq!(prepare(&doc).unwrap_err().code(), "invalid_input");
        let mut doc = input();
        doc.safety.load_ceiling.direct = 1.5;
        assert_eq!(prepare(&doc).unwrap_err().code(), "invalid_input");
        let mut doc = input();
        doc.safety.symptom_rows[0].level = 9;
        assert_eq!(prepare(&doc).unwrap_err().code(), "invalid_input");
        let mut doc = input();
        doc.safety
            .symptom_rows
            .push(doc.safety.symptom_rows[0].clone());
        assert_eq!(prepare(&doc).unwrap_err().code(), "invalid_input");
        let mut doc = input();
        doc.safety.flare_policy.back_region = "not_a_region".to_string();
        assert_eq!(prepare(&doc).unwrap_err().code(), "invalid_input");
    }

    #[test]
    fn a_recovery_session_is_the_minimum_shape_without_a_top_set() {
        let mut input = crate::test_support::input();
        input.constraints.top_set.intent = TopSetIntent::Required;
        input.session_fit.illness_recovery = Some(crate::input::IllnessRecovery {
            target_minutes: None,
        });
        let mut out = input.clone();
        prepare_illness_recovery(&mut out);
        assert_eq!(out.constraints.top_set.intent, TopSetIntent::Off);
        assert!(out.session_fit.minimum.requested);
        assert!(!out.session_fit.minimum.include_main);
        assert_eq!(
            out.session_fit.minimum.target_minutes,
            Some(out.session_fit.config.default_target_minutes)
        );
        input.session_fit.illness_recovery = None;
        let mut untouched = input.clone();
        prepare_illness_recovery(&mut untouched);
        assert_eq!(untouched, input);
    }
}

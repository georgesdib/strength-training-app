//! Core derivation of PR 1 facts from raw inputs (schema v18, issue #98).
//!
//! The adapter supplies raw dated facts and resolved YAML policy. This pass
//! derives the session hinge day, block week, DUP plan/per-slot scheme,
//! competition window and top-set RIR, top-set eligibility facts, exposure
//! inputs and continuity anchors before the existing selection pipeline runs.

use std::collections::BTreeSet;

use crate::dates::Date;
use crate::input::{
    Candidate, CompetitionSettings, ContinuityAnchor, DupSlot, E1rmBasis, ExposureInputs,
    LoadFactKind, ResolverInput, Role, SlotInput, TopSetBlockers, TopSetConstraint,
    UndulationFacts, UndulationInput,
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
enum CompetitionWindow {
    None,
    Peak,
    Taper,
}

fn competition_window(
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

fn block_week(calendar: &crate::input::CalendarInput, session_date: &str) -> Option<u32> {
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

fn continuity_anchor(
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

/// Derive every PR 1 core-owned fact from the raw document (schema v18).
///
/// # Errors
/// [`ResolveError::InvalidInput`] when a required raw fact or configured
/// scheme is missing or malformed.
pub fn prepare(input: &ResolverInput) -> Result<ResolverInput, ResolveError> {
    let mut out = input.clone();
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
        candidate.e1rm_basis = Some(E1rmBasis {
            kg: 200.0,
            quality: crate::input::E1rmQuality::Ok,
            age_days: Some(3),
            selector: "test".to_string(),
        });
        candidate.load_fact.kind = LoadFactKind::E1rm;
        doc.slots[0].candidates = vec![candidate];
        let prepared = prepare(&doc).unwrap();
        let prepared_candidate = &prepared.slots[0].candidates[0];
        assert!(prepared_candidate.top_set_would_apply.unwrap());
        assert_eq!(
            prepared_candidate.exposure.as_ref().unwrap().e1rm_quality,
            Some(crate::input::E1rmQuality::Ok)
        );
        assert!(prepared.slots[0].dup.is_some());
    }
}

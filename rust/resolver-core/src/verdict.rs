//! The verdict on a resolved session and its figures (#157 C2, C4).
//!
//! Constraint vetoes and suitability warnings, whether each item can be
//! executed, the planning minute estimate, the load stack and each item's
//! summary intensity, all from the values the items are printed with. The
//! host renders wording and copies the figures.

use std::collections::BTreeMap;

use crate::input::{Candidate, LoadFactKind, ResolverInput, SlotInput};
use crate::output::{
    Issue, IssueCode, LoadStackItem, SlotAssignment, SpinalWeekOutcome, TopSetStatus, Verdict, Veto,
};
use crate::session_fit::round1;

/// A milligram is far below any plate; the same tolerance the host used.
const PLATE_TOLERANCE: f64 = 0.000_001;

/// Whether a load can be built from the exercise's increment.
fn is_multiple_of(load_kg: f64, increment_kg: f64) -> bool {
    let steps = (load_kg / increment_kg).round();
    (load_kg - steps * increment_kg).abs() <= PLATE_TOLERANCE
}

/// Four decimals, correctly rounded with ties to even.
fn round4(value: f64) -> f64 {
    format!("{value:.4}").parse().unwrap_or(value)
}

/// One item as printed.
struct Printed<'a> {
    slot: &'a SlotInput,
    candidate: &'a Candidate,
    entry: &'a SlotAssignment,
    load_kg: Option<f64>,
    rir: Option<u32>,
    /// `(sets, load)` of each printed group; empty for a plain item.
    groups: Vec<(u32, Option<f64>)>,
}

fn printed<'a>(input: &'a ResolverInput, entry: &'a SlotAssignment) -> Option<Printed<'a>> {
    let slot = input.slots.iter().find(|slot| slot.id == entry.slot_id)?;
    let candidate = slot
        .candidates
        .iter()
        .find(|candidate| candidate.exercise_id == entry.exercise_id)?;
    let block = entry.load_kg.and_then(|_| {
        entry
            .top_set
            .as_ref()
            .filter(|block| block.status == TopSetStatus::Applied)
    });
    let shown: Vec<_> = block
        .and_then(|block| block.top_set.as_ref().map(|top| (top, &block.back_offs)))
        .map_or_default(|(top, back_offs)| std::iter::once(top).chain(back_offs).collect());
    let (load_kg, rir) = match shown.last() {
        Some(group) => (group.load_kg, group.rir.map(u32::from)),
        None => (
            entry.load_kg,
            entry.effective_rir.map(u32::from).or_else(|| {
                (!slot.scheme.power)
                    .then(|| slot.scheme.rir_low.map(u32::from))
                    .flatten()
            }),
        ),
    };
    Some(Printed {
        slot,
        candidate,
        entry,
        load_kg,
        rir,
        groups: shown.iter().map(|g| (g.sets, g.load_kg)).collect(),
    })
}

fn bodyweight_total(item: &Printed<'_>) -> bool {
    let dose = matches!(item.entry.dose, Some(crate::input::DoseCeiling::Bodyweight));
    item.load_kg.is_some()
        && (dose || (item.candidate.bodyweight && item.entry.load_kg == Some(0.0)))
}

fn issues(input: &ResolverInput, item: &Printed<'_>, out: &mut Vec<Issue>) {
    let mut push = |code, rir_window| {
        out.push(Issue {
            code,
            exercise_id: item.candidate.exercise_id.clone(),
            rir_window,
        });
    };
    let Some(load) = item.load_kg else {
        push(IssueCode::NoLoad, None);
        return;
    };
    if load == 0.0 && bodyweight_total(item) {
        return;
    }
    if load <= 0.0 {
        push(IssueCode::LoadNotPositive, None);
    }
    let increment = item
        .candidate
        .load_increment_kg
        .filter(|step| *step > 0.0)
        .unwrap_or(item.candidate.rounding_increment_kg);
    if increment > 0.0 && !is_multiple_of(load, increment) {
        push(IssueCode::LoadNotExecutable, None);
    }
    // PRG-SCHED-001: direct erector work never belongs on the hinge day.
    if item.candidate.direct_erector && input.session.hinge_day {
        push(IssueCode::ErectorOnHingeDay, None);
    }
    // PRG-RIR-001: the effort window is a rule, not a suggestion.
    if item.candidate.primary_compound && !item.slot.scheme.power {
        if let (Some(rir), Some(window)) = (item.rir, item.candidate.rir_window) {
            if !(u32::from(window.min)..=u32::from(window.max)).contains(&rir) {
                push(IssueCode::RirOutsideWindow, Some(window));
            }
        }
    }
}

/// The cumulative load factor an item carries (see `load_reduction`).
fn load_factor(input: &ResolverInput, item: &Printed<'_>) -> f64 {
    let reduction = &item.entry.load_reduction;
    if let Some(factor) = reduction.technique_factor {
        return factor;
    }
    let floor = input.settings.modifiers.automatic_load_stack_floor;
    if item.entry.load_stack_capped && item.load_kg.is_some_and(|l| l != 0.0) && floor > 0.0 {
        return floor;
    }
    let basis = item.candidate.e1rm_basis.as_ref().map(|basis| basis.kg);
    match (item.entry.load_kg, item.entry.adjusted_e1rm_kg, basis) {
        (Some(_), Some(adjusted), Some(basis))
            if basis != 0.0 && item.candidate.load_fact.kind == LoadFactKind::E1rm =>
        {
            adjusted / basis
        }
        _ => reduction.continuity_factor * reduction.factor * reduction.deload_load_ratio,
    }
}

/// Which modifiers are behind a stacked reduction, in report order.
fn components(item: &Printed<'_>) -> Vec<String> {
    let refs = &item.entry.load_reduction.rationale_refs;
    let cites = |rule: &str| {
        refs.iter()
            .any(|r| r == rule || r.strip_prefix(rule).is_some_and(|r| r.starts_with(':')))
    };
    let mut found = Vec::new();
    if item.candidate.decay_factor < 1.0 {
        found.push("e1RM decay");
    }
    for (rule, label) in [
        ("injury_ceiling", "injury ceiling"),
        ("per_lift_adjustment", "per-lift adjustment"),
        ("MOD-GAP-001", "continuity"),
        ("MOD-DELOAD-001", "deload"),
        ("MOD-TECH-001", "technique throttle"),
    ] {
        if cites(rule) {
            found.push(label);
        }
    }
    if found.is_empty() {
        found.push("load modifiers");
    }
    found.into_iter().map(str::to_string).collect()
}

/// Set-weighted mean working load as a fraction of e1RM.
pub(crate) fn intensity(
    load_kg: Option<f64>,
    e1rm_kg: Option<f64>,
    groups: &[(u32, Option<f64>)],
) -> Option<f64> {
    let load = load_kg.filter(|load| *load != 0.0)?;
    let e1rm = e1rm_kg.filter(|e1rm| *e1rm != 0.0)?;
    if groups.is_empty() {
        return Some(load / e1rm);
    }
    let mut sets = 0.0;
    let mut weighted = 0.0;
    for (group_sets, group_load) in groups {
        let group_load = (*group_load)?;
        sets += f64::from(*group_sets);
        weighted += group_load * f64::from(*group_sets);
    }
    (sets > 0.0).then(|| weighted / sets / e1rm)
}

/// The verdict on the session `assignment` describes.
pub(crate) fn judge(
    input: &ResolverInput,
    assignment: &[SlotAssignment],
    spinal_week: &SpinalWeekOutcome,
) -> Verdict {
    let items: Vec<Printed<'_>> = assignment
        .iter()
        .filter_map(|entry| printed(input, entry))
        .collect();
    let mut vetoes = Vec::new();
    let mut warnings = Vec::new();
    let mut found = Vec::new();
    let mut intensities = BTreeMap::new();
    let mut load_stack = Vec::new();
    let mut seconds = 0.0;
    let floor = input.settings.modifiers.automatic_load_stack_floor;
    let config = &input.session_fit.config;
    for item in &items {
        let id = &item.candidate.exercise_id;
        if let Some(reason) = &item.candidate.veto_reason {
            vetoes.push(Veto {
                exercise_id: id.clone(),
                reason: reason.clone(),
            });
        }
        if let Some(rating) = item.candidate.suitability {
            if !rating.can_do {
                vetoes.push(Veto {
                    exercise_id: id.clone(),
                    reason: "suitability: can_do = 0".to_string(),
                });
            } else if !rating.will_do {
                warnings.push(format!(
                    "{id}: you said you will not do it; a substitution is needed"
                ));
            } else if rating.feels_bad {
                warnings.push(format!("{id}: rated as feeling bad; consider a substitute"));
            }
        }
        issues(input, item, &mut found);
        let e1rm = item
            .entry
            .adjusted_e1rm_kg
            .or_else(|| item.candidate.e1rm_basis.as_ref().map(|basis| basis.kg));
        if let Some(value) = intensity(item.load_kg, e1rm, &item.groups) {
            intensities.insert(item.entry.slot_id.clone(), value);
        }
        let factor = load_factor(input, item);
        if item.load_kg.is_some_and(|l| l != 0.0) && factor <= floor + 1e-9 {
            load_stack.push(LoadStackItem {
                exercise_id: id.clone(),
                factor: round4(factor),
                reduction_pct: round1((1.0 - factor) * 100.0),
                components: components(item),
            });
        }
        let rest = f64::from(item.slot.scheme.rest_seconds.unwrap_or(0));
        let warmups = u32::try_from(item.entry.warmups.len()).unwrap_or(u32::MAX);
        seconds += f64::from(item.entry.sets) * (f64::from(config.set_seconds) + rest)
            + f64::from(warmups) * f64::from(config.warmup_set_seconds);
    }
    load_stack.sort_by(|a, b| {
        a.factor
            .total_cmp(&b.factor)
            .then_with(|| a.exercise_id.cmp(&b.exercise_id))
    });
    Verdict {
        athlete_state_recorded: input.safety.athlete_state_recorded,
        vetoes,
        warnings,
        issues: found,
        spinal_over_cap: spinal_week.cost > spinal_week.cap,
        session_minutes: round1(seconds / 60.0),
        load_stack,
        intensities,
    }
}

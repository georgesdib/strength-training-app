//! Technique throttle, minimum session and time fit (schema v9,
//! issue #96 PR C): the final post-conversion reductions
//! live in the core.
//!
//! Stage order: technique throttle
//! (MOD-TECH-001, user-declared, one session), then the minimum
//! session (MOD-MIN-001, user-selected volume-only trim), then
//! time fit (MOD-TIME-001, the automatic fit to the profile's
//! required maximum). All three run on the winner after the
//! exposure/MRV/spinal trims and top-set structure, after the
//! reductions that moved in PR A/B: technique sees the cumulative automatic load factor
//! and compares against it (never multiplying on top), minimum
//! and time fit only take sets/exercises away and never change
//! load, RIR, reps, rest or identity.
//!
//! Methodology: `docs/technical/methodology/TECHNIQUE-THROTTLE.md`
//! (MOD-TECH-001) and the minimum/time-fit rules in
//! `docs/technical/methodology/RESOLVER-ALGORITHM.md`; constants
//! are YAML-owned and supplied in `session_fit` facts, never
//! compiled in. Notes and warnings carry the documented shapes and
//! wording (RESOLVER-ALGORITHM.md); conversion re-inserts each
//! warning at its documented pipeline position.

use crate::evaluator::EPSILON;
use crate::input::{DoseCeiling, ResolverInput, RirWindow};
use crate::loads::round_down;
use crate::output::{
    MinimumOutcome, RemovedSlot, TechniqueOutcome, TimeFitOutcome, TopSetBlock, TopSetStatus,
    Warning,
};
use crate::programme::{spinal_week, trim_num, SpinalWeekItem};
use crate::rir::WorkingRir;

/// Load state of one winning item as the fit stages judge it.
/// The value travels only when the core knows it (core-solved or
/// dose); an adapter-supplied positive load is `Positive(None)` —
/// executable and reducible, with conversion scaling the value
/// only it knows by the core-decided ratio.
#[derive(Debug, Clone, PartialEq)]
pub enum FitLoad {
    Positive(Option<f64>),
    /// Unweighted bodyweight work: load 0 is correct, not missing,
    /// and total bodyweight is not a plate to remove.
    BodyweightTotalZero,
    /// A known zero that is not bodyweight work.
    Zero,
    /// No executable load; the reason is the item's
    /// unknown-load wording, for the minimum gate's issue list.
    Unknown(String),
}

/// One winning item as the session-fit stages see it: post-trim
/// sets, top-set structure decided, load solved or classified,
/// warm-up ramp counted after technique (the ramp derives from
/// the final load, as documented in RESOLVER-ALGORITHM.md).
#[derive(Debug, Clone, PartialEq)]
#[allow(clippy::struct_excessive_bools)] // independent item facts, each read separately
pub struct FitItem {
    pub slot_id: String,
    pub exercise_id: String,
    pub essential: bool,
    pub pattern: Option<String>,
    /// Power/quality work: no RIR target, never throttled.
    pub power: bool,
    pub sets: u32,
    pub rest_seconds: Option<u32>,
    pub reps_low: u32,
    /// Summary RIR (back-off group when structured).
    pub effective_rir: Option<WorkingRir>,
    pub load: FitLoad,
    /// Summary load when the core knows it.
    pub load_kg: Option<f64>,
    /// Cumulative automatic load factor (technique compares).
    pub cumulative_factor: f64,
    pub rounding_increment_kg: f64,
    pub top_set: Option<TopSetBlock>,
    /// Warm-up rungs the core ramp produced (estimate cost).
    pub warmup_count: usize,
    pub spinal_cost: Option<f64>,
    pub direct_erector: bool,
    pub primary_compound: bool,
    pub rir_window: Option<RirWindow>,
    /// Erector-dose load ceiling when the dose branch ran;
    /// technique scales an added-load ceiling like any external
    /// load and leaves a bodyweight ceiling alone.
    pub dose: Option<DoseCeiling>,
    pub technique_ratio: f64,
    pub technique_factor: Option<f64>,
    pub rationale_refs: Vec<String>,
}

impl FitItem {
    fn scoped(&self, include_main: bool, patterns: Option<&[String]>) -> bool {
        match patterns {
            None => self.essential,
            Some(scope) => {
                self.pattern
                    .as_deref()
                    .is_some_and(|pattern| scope.iter().any(|named| named == pattern))
                    || (include_main && self.essential)
            }
        }
    }

    fn groups_applied(&self) -> bool {
        self.top_set
            .as_ref()
            .is_some_and(|block| block.status == TopSetStatus::Applied && block.top_set.is_some())
    }
}

/// Round the estimate to one decimal, half-even, via
/// format-then-parse like the note rounding in `programme`.
/// Needed because the minimum/time-fit targets and notes are
/// stated at one-decimal precision; comparing unrounded
/// estimates against them would trim on sub-0.1-minute noise.
#[must_use]
pub fn round1(value: f64) -> f64 {
    format!("{value:.1}").parse().unwrap_or(value)
}

/// The minimum/time-fit planning estimate over the kept items:
/// `sum(sets * (set_seconds + rest)) + warmups * warmup_seconds`,
/// minutes rounded to one decimal. Constants are the
/// minimum-session YAML values supplied in `session_fit.config`,
/// not the volume budget's time constants.
#[must_use]
pub fn estimate_minutes(input: &ResolverInput, items: &[FitItem], kept: &[bool]) -> f64 {
    let cfg = &input.session_fit.config;
    let mut total = 0.0;
    for (item, keep) in items.iter().zip(kept) {
        if !keep {
            continue;
        }
        let rest = f64::from(item.rest_seconds.unwrap_or(0));
        total += f64::from(item.sets) * (f64::from(cfg.set_seconds) + rest);
        total += f64::from(u32::try_from(item.warmup_count).unwrap_or(u32::MAX))
            * f64::from(cfg.warmup_set_seconds);
    }
    round1(total / 60.0)
}

/// Apply the technique throttle to the winner. Returns the
/// outcome and warning, or `(None, None)` when not requested.
///
/// The load cap compares with the cumulative factor the
/// automatic modifiers already applied and never multiplies on
/// top, so an already-reduced item is left alone; the RIR floor
/// still applies. Bodyweight-total and unknown loads are not
/// reducible and are named, never silently scaled. Structured
/// groups scale by the same ratio so the top/back-off
/// distinction survives; the summary follows the back-off group.
#[must_use]
#[allow(clippy::too_many_lines)]
pub fn apply_technique(
    input: &ResolverInput,
    items: &mut [FitItem],
) -> (Option<TechniqueOutcome>, Option<Warning>) {
    let facts = &input.session_fit.technique;
    if !facts.requested {
        return (None, None);
    }
    let patterns = facts.patterns.as_deref();
    let scoped_any = items
        .iter()
        .any(|item| item.scoped(facts.include_main, patterns));
    if !scoped_any {
        let reason = match patterns {
            None => "no main-lift item to throttle".to_string(),
            Some([only]) => {
                format!("no exercise in this session matches pattern '{only}'")
            }
            Some(scope) => {
                let listed = scope
                    .iter()
                    .map(|pattern| format!("'{pattern}'"))
                    .collect::<Vec<_>>()
                    .join(", ");
                format!("no exercise in this session matches patterns [{listed}]")
            }
        };
        let outcome = TechniqueOutcome {
            requested: true,
            applied: false,
            status: "no_match".to_string(),
            reason: reason.clone(),
            pattern: facts.pattern_note.clone(),
            load_multiplier: facts.load_multiplier,
            rir_floor: facts.rir_floor,
            changed: Vec::new(),
            load_not_reducible: Vec::new(),
        };
        return (
            Some(outcome),
            Some(Warning {
                code: "technique_throttle".to_string(),
                message: format!("MOD-TECH-001 not applied: {reason}"),
                slot_id: None,
            }),
        );
    }

    let mut changed: Vec<String> = Vec::new();
    let mut capped: Vec<String> = Vec::new();
    let mut floored: Vec<String> = Vec::new();
    let mut not_reducible: Vec<String> = Vec::new();
    for item in items.iter_mut() {
        if !item.scoped(facts.include_main, patterns) {
            continue;
        }
        if item.power || item.effective_rir.is_none() {
            // Power work has no RIR target and cannot be
            // throttled by one (DEC-POWER-02).
            continue;
        }
        let prior_rir = item.effective_rir;
        let mut rir = prior_rir.map(|value| value.clamp(facts.rir_floor, facts.rir_cap));
        let prior_load = item.load_kg;
        let mut new_load = prior_load;
        let mut applied = 1.0;
        let mut target_factor: Option<f64> = None;
        match &item.load {
            FitLoad::Positive(_) => {
                // Compare, never multiply: never make an
                // already-reduced item worse.
                let target = item.cumulative_factor.min(facts.load_multiplier);
                applied = if item.cumulative_factor > 0.0 {
                    target / item.cumulative_factor
                } else {
                    1.0
                };
                if applied < 1.0 - EPSILON {
                    target_factor = Some(target);
                    if let Some(load) = prior_load {
                        new_load = Some(round_down(load * applied, item.rounding_increment_kg));
                    }
                }
            }
            FitLoad::BodyweightTotalZero | FitLoad::Zero | FitLoad::Unknown(_) => {
                not_reducible.push(item.exercise_id.clone());
            }
        }

        // Structured groups scale/floor with the summary; the
        // summary then follows the back-off group.
        let mut group_load_changed = false;
        let mut group_rir_changed = false;
        if item.groups_applied() {
            if let Some(block) = item.top_set.as_mut() {
                let mut groups: Vec<&mut crate::output::SetGroup> = Vec::new();
                if let Some(top) = block.top_set.as_mut() {
                    groups.push(top);
                }
                groups.extend(block.back_offs.iter_mut());
                for group in groups {
                    if let Some(load) = group.load_kg {
                        if load > 0.0
                            && !matches!(item.load, FitLoad::BodyweightTotalZero)
                            && applied < 1.0 - EPSILON
                        {
                            let candidate = round_down(load * applied, item.rounding_increment_kg);
                            if (candidate - load).abs() > EPSILON {
                                group.load_kg = Some(candidate);
                                group_load_changed = true;
                            }
                        }
                    }
                    if let Some(group_rir) = group.rir {
                        let candidate = group_rir.clamp(facts.rir_floor, facts.rir_cap);
                        if candidate != group_rir {
                            group.rir = Some(candidate);
                            group_rir_changed = true;
                        }
                    }
                }
                let summary = block.back_offs.last().or(block.top_set.as_ref());
                if let Some(summary) = summary {
                    new_load = summary.load_kg;
                    if summary.rir.is_some() {
                        rir = summary.rir;
                    }
                }
            }
        }

        // An adapter-supplied positive load the core cannot see:
        // a ratio below one is a cap, even if conversion's
        // rounding later absorbs it (documented deviation; the
        // value only the adapter knows cannot be judged here).
        let supplied_capped =
            matches!(item.load, FitLoad::Positive(None)) && applied < 1.0 - EPSILON;
        let load_changed = group_load_changed
            || supplied_capped
            || match (new_load, prior_load) {
                (Some(new), Some(prior)) => (new - prior).abs() > EPSILON,
                _ => false,
            };
        if load_changed {
            capped.push(item.exercise_id.clone());
        }
        if group_rir_changed || rir != prior_rir {
            floored.push(item.exercise_id.clone());
        }
        if !load_changed && rir == prior_rir && !group_load_changed && !group_rir_changed {
            continue;
        }
        changed.push(item.exercise_id.clone());
        item.load_kg = new_load;
        item.effective_rir = rir;
        item.technique_ratio = applied;
        if target_factor.is_some() {
            item.technique_factor = target_factor;
            if let Some(DoseCeiling::AddedKg { kg }) = item.dose {
                item.dose = Some(DoseCeiling::AddedKg {
                    kg: round_down(kg * applied, item.rounding_increment_kg),
                });
            }
        }
        item.rationale_refs.push("MOD-TECH-001".to_string());
    }

    let (status, reason) = if !changed.is_empty() {
        let mut pieces: Vec<String> = Vec::new();
        if !capped.is_empty() {
            pieces.push(format!(
                "load capped at {:.2} on {}",
                facts.load_multiplier,
                capped.join(", ")
            ));
        }
        if !floored.is_empty() {
            pieces.push(format!(
                "RIR floor {} on {}",
                facts.rir_floor,
                floored.join(", ")
            ));
        }
        if !not_reducible.is_empty() {
            pieces.push(format!(
                "load not reducible on {}",
                not_reducible.join(", ")
            ));
        }
        ("applied", pieces.join("; "))
    } else if !not_reducible.is_empty() {
        (
            "not_applicable",
            format!(
                "load not reducible and RIR already at or above the floor on {}",
                not_reducible.join(", ")
            ),
        )
    } else {
        (
            "already_reduced",
            format!(
                "already at or below the {:.2} load factor and RIR floor",
                facts.load_multiplier
            ),
        )
    };
    let applied = !changed.is_empty();
    let message = if applied {
        format!("MOD-TECH-001: user-declared technique throttle; {reason}; this session only")
    } else {
        format!("MOD-TECH-001 not applied: {reason}")
    };
    (
        Some(TechniqueOutcome {
            requested: true,
            applied,
            status: status.to_string(),
            reason,
            pattern: facts.pattern_note.clone(),
            load_multiplier: facts.load_multiplier,
            rir_floor: facts.rir_floor,
            changed,
            load_not_reducible: not_reducible,
        }),
        Some(Warning {
            code: "technique_throttle".to_string(),
            message,
            slot_id: None,
        }),
    )
}

/// Format a float for the gate's issue wording: `0.0`,
/// `2.5`, never a bare integer. Needed because issue strings
/// are a stable, machine-read vocabulary (checker and notes
/// match them exactly), so integral loads must not render as
/// bare integers.
fn float_wording(value: f64) -> String {
    // Exact integer-valued check is the point (stable wording).
    #[allow(clippy::float_cmp)]
    if value == value.trunc() && value.is_finite() && value.abs() < 1e16 {
        format!("{value:.1}")
    } else {
        trim_num(value)
    }
}

fn is_multiple(load: f64, increment: f64) -> bool {
    if increment <= 0.0 {
        return true;
    }
    let remainder = load % increment;
    remainder <= EPSILON || (increment - remainder) <= EPSILON
}

/// Executability issues for the minimum gate, in the
/// documented order and wording (MOD-MIN-001): per item (unknown load,
/// non-positive load, non-executable increment, direct erector
/// on a hinge day, primary-compound RIR outside its window),
/// then the weekly spinal cap on the scaled cost. A hard veto
/// cannot appear here: vetoed/can't-do candidates are hard
/// eligibility exclusions, so a chosen item is never vetoed —
/// the checker re-derives that invariant.
#[must_use]
pub fn executability_issues(input: &ResolverInput, items: &[FitItem]) -> Vec<String> {
    let mut issues: Vec<String> = Vec::new();
    for item in items {
        match &item.load {
            FitLoad::Unknown(reason) => {
                issues.push(format!("NO_LOAD:{}:{reason}", item.exercise_id));
                continue;
            }
            FitLoad::BodyweightTotalZero => continue,
            FitLoad::Zero => {
                issues.push(format!("LOAD_NOT_POSITIVE:{}:0.0", item.exercise_id));
            }
            FitLoad::Positive(_) => {}
        }
        if let Some(load) = item.load_kg {
            if load > 0.0 && !is_multiple(load, item.rounding_increment_kg) {
                issues.push(format!(
                    "LOAD_NOT_EXECUTABLE:{}:{} is not a multiple of {}",
                    item.exercise_id,
                    float_wording(load),
                    float_wording(item.rounding_increment_kg)
                ));
            }
        }
        // Hinge-day is a supplied judged fact (schema v10); the
        // core never parses session-type vocabulary.
        if item.direct_erector && input.session.hinge_day {
            issues.push(format!("ERECTOR_ON_HINGE_DAY:{}", item.exercise_id));
        }
        if item.primary_compound && !item.power {
            if let (Some(rir), Some(window)) = (item.effective_rir, item.rir_window) {
                if rir < window.min || rir > window.max {
                    issues.push(format!(
                        "RIR_OUTSIDE_WINDOW:{}:{rir} not in {}-{}",
                        item.exercise_id, window.min, window.max
                    ));
                }
            }
        }
    }
    // Weekly spinal cap on the scaled cost the rule itself uses
    // (prior cost + this session's exposures, set/intensity band
    // factors), judged post-technique on the throttled items.
    let proposed: Vec<SpinalWeekItem<'_>> = items
        .iter()
        .map(|item| SpinalWeekItem {
            exercise_id: item.exercise_id.as_str(),
            sets: item.sets,
            reps_low: item.reps_low,
            effective_rir: item.effective_rir,
            spinal_cost: item.spinal_cost,
        })
        .collect();
    let week = spinal_week(input, &proposed);
    if week.cost > week.cap {
        let composition = week
            .mix
            .iter()
            .map(|entry| format!("{} x{}", entry.exercise_id, entry.exposures))
            .collect::<Vec<_>>()
            .join(", ");
        issues.push(format!(
            "SPINAL_CAP:{}:cost {} exceeds cap {}{}",
            week.week,
            trim_num(week.cost),
            trim_num(week.cap),
            if composition.is_empty() {
                String::new()
            } else {
                format!(" ({composition})")
            }
        ));
    }
    issues
}

/// Apply the minimum session to the winner (post-technique).
/// `kept` tracks whole-exercise removals across minimum and
/// time fit. Returns `(None, None)` when not requested.
///
/// Reduction order (MOD-MIN-001 tiers, owner decision
/// 2026-12-30): exercise by exercise in reverse template order —
/// trim sets from one non-essential exercise at a time, to zero
/// (the exercise is then gone), then repeat with the next,
/// stopping as soon as the target is met, which may leave the
/// exercise being trimmed with fewer sets. Never round-robin
/// thinning across exercises: earlier exercises keep their
/// planned dose. The accessory floor bounds only the last
/// remaining item (a minimum session is never trimmed to
/// empty); then — only with the deeper tier — essential sets
/// fall to the main floor. Never adds work, never changes
/// load/RIR.
#[must_use]
#[allow(clippy::too_many_lines)]
pub fn apply_minimum(
    input: &ResolverInput,
    items: &mut [FitItem],
    kept: &mut [bool],
) -> (Option<MinimumOutcome>, Option<Warning>) {
    let facts = &input.session_fit.minimum;
    if !facts.requested {
        return (None, None);
    }
    let cfg = &input.session_fit.config;
    let target = facts.target_minutes.unwrap_or(cfg.default_target_minutes);
    let kept_items: Vec<FitItem> = items
        .iter()
        .zip(kept.iter())
        .filter(|(_, keep)| **keep)
        .map(|(item, _)| item.clone())
        .collect();
    let issues = executability_issues(input, &kept_items);
    // An explicit accessory-only session arrives shaped to its
    // target; when it already fits, no core trim is needed and
    // the executability gate (which refuses to hide a
    // non-executable session behind volume reduction) does not
    // turn the requested shape into an unavailable minimum.
    // Unknown loads remain item issues downstream. Trimming an
    // over-target shaped session still requires executability.
    let shaped_fits =
        facts.accessories_only && estimate_minutes(input, items, kept) <= f64::from(target);
    if !issues.is_empty() && !shaped_fits {
        // A hard veto / non-executable session refuses volume
        // reduction rather than hiding behind it.
        let reason = format!("prescription is not executable: {}", issues.join("; "));
        return (
            Some(MinimumOutcome {
                requested: true,
                applied: false,
                status: "unavailable".to_string(),
                reason: reason.clone(),
                target_minutes: target,
                include_main: facts.include_main,
                accessories_only: facts.accessories_only,
                before_minutes: None,
                after_minutes: None,
                removed_sets: None,
                removed_exercises: None,
                removed_slots: Vec::new(),
            }),
            Some(Warning {
                code: "minimum_session".to_string(),
                message: format!("MOD-MIN-001 not applied: {reason}"),
                slot_id: None,
            }),
        );
    }
    let before = estimate_minutes(input, items, kept);
    if before <= f64::from(target) {
        let reason = format!(
            "estimated {} min is already within {target} min",
            trim_num(before)
        );
        return (
            Some(MinimumOutcome {
                requested: true,
                applied: false,
                status: "already_short".to_string(),
                reason: reason.clone(),
                target_minutes: target,
                include_main: facts.include_main,
                accessories_only: facts.accessories_only,
                before_minutes: Some(before),
                after_minutes: Some(before),
                removed_sets: Some(0),
                removed_exercises: Some(Vec::new()),
                removed_slots: Vec::new(),
            }),
            // An explicit accessory-only session arrives already
            // shaped to its target adapter-side; the core trim
            // having nothing to cut is the requested shape
            // fitting, not MOD-MIN-001 failing to apply, so it
            // carries no warning. Conversion merges the shape
            // provenance into the note.
            if facts.accessories_only {
                None
            } else {
                Some(Warning {
                    code: "minimum_session".to_string(),
                    message: format!("MOD-MIN-001 not applied: already_short; {reason}"),
                    slot_id: None,
                })
            },
        );
    }

    let mut removed_sets = 0_u32;
    let mut removed_exercises: Vec<String> = Vec::new();
    let mut removed_slots: Vec<RemovedSlot> = Vec::new();
    // Exercise by exercise, reverse order: concentrate the cut
    // on one non-essential exercise at a time (see the order
    // contract above), never thinning every exercise to the
    // floor round-robin.
    for index in (0..items.len()).rev() {
        if !kept[index] || items[index].essential {
            continue;
        }
        while items[index].sets > 0 && estimate_minutes(input, items, kept) > f64::from(target) {
            let remaining = kept.iter().filter(|keep| **keep).count();
            if remaining <= 1 && items[index].sets <= cfg.accessory_floor_sets {
                break;
            }
            items[index].sets -= 1;
            removed_sets += 1;
            if items[index].sets == 0 {
                removed_exercises.push(items[index].exercise_id.clone());
                removed_slots.push(RemovedSlot {
                    slot_id: items[index].slot_id.clone(),
                    exercise_id: items[index].exercise_id.clone(),
                });
                kept[index] = false;
            } else if !items[index]
                .rationale_refs
                .iter()
                .any(|reference| reference == "MOD-MIN-001")
            {
                items[index].rationale_refs.push("MOD-MIN-001".to_string());
            }
        }
        if estimate_minutes(input, items, kept) <= f64::from(target) {
            break;
        }
    }
    // Deeper tier: essential sets to the main floor.
    if facts.include_main && estimate_minutes(input, items, kept) > f64::from(target) {
        for index in (0..items.len()).rev() {
            if !kept[index] || !items[index].essential {
                continue;
            }
            if items[index].sets > cfg.main_lift_floor_sets {
                removed_sets += items[index].sets - cfg.main_lift_floor_sets;
                items[index].sets = cfg.main_lift_floor_sets;
                items[index].rationale_refs.push("MOD-MIN-001".to_string());
                if estimate_minutes(input, items, kept) <= f64::from(target) {
                    break;
                }
            }
        }
    }

    let after = estimate_minutes(input, items, kept);
    let (status, reason) = if after > f64::from(target) {
        (
            "partial",
            format!(
                "floors reached at an estimated {} min; target {target} min",
                trim_num(after)
            ),
        )
    } else {
        (
            "applied",
            format!(
                "estimated {} -> {} min; target {target} min",
                trim_num(before),
                trim_num(after)
            ),
        )
    };
    let applied = removed_sets > 0 || !removed_exercises.is_empty();
    let message = if applied {
        format!("MOD-MIN-001: {status}; {reason}; load and RIR unchanged")
    } else {
        format!("MOD-MIN-001 not applied: {status}; {reason}")
    };
    (
        Some(MinimumOutcome {
            requested: true,
            applied,
            status: status.to_string(),
            reason,
            target_minutes: target,
            include_main: facts.include_main,
            accessories_only: facts.accessories_only,
            before_minutes: Some(before),
            after_minutes: Some(after),
            removed_sets: Some(removed_sets),
            removed_exercises: Some(removed_exercises),
            removed_slots,
        }),
        Some(Warning {
            code: "minimum_session".to_string(),
            message,
            slot_id: None,
        }),
    )
}

/// Apply time fit to the winner (post-minimum). Returns
/// `(None, None)` only for a forced document (`enabled` false),
/// whose shape is already fixed.
///
/// Reduction order (MOD-TIME-001): accessory sets one at a
/// time to the floor, accessory exercises whole (never the last
/// remaining item), then essential sets one at a time to the
/// main floor. An unknown load does not disable the fit (see
/// the deviation note in the body). Trimming and reaching the
/// target are separate answers: a partial fit reports both.
#[must_use]
#[allow(clippy::too_many_lines)]
pub fn apply_time_fit(
    input: &ResolverInput,
    items: &mut [FitItem],
    kept: &mut [bool],
) -> (Option<TimeFitOutcome>, Option<Warning>) {
    let facts = &input.session_fit.time_fit;
    if !facts.enabled {
        return (None, None);
    }
    let cfg = &input.session_fit.config;
    let target = facts.target_minutes;
    let before = estimate_minutes(input, items, kept);
    let outcome = |status: &str,
                   reason: String,
                   after: f64,
                   applied: bool,
                   trimmed_accessory: u32,
                   trimmed_essential: u32,
                   removed_exercises: Vec<String>,
                   removed_slots: Vec<RemovedSlot>| TimeFitOutcome {
        target_minutes: target,
        before_minutes: before,
        after_minutes: after,
        applied,
        target_met: after <= f64::from(target),
        status: status.to_string(),
        reason,
        removed_sets: trimmed_accessory + trimmed_essential,
        trimmed_accessory_sets: trimmed_accessory,
        trimmed_essential_sets: trimmed_essential,
        removed_exercises,
        removed_slots,
        main_lifts_preserved: true,
        main_lift_sets_reduced: trimmed_essential > 0,
    };
    // Deliberate design choice (owner principle: sanity and
    // safety first): an unknown load does not disable
    // the time ceiling. The estimate needs sets/rest/warm-ups
    // only, and trimming sets cannot make an unknown load less
    // executable; power/bodyweight work therefore no longer
    // vetoes time fit for the whole session.
    if before <= f64::from(target) {
        let reason = format!(
            "estimated {} min is already within {target} min",
            trim_num(before)
        );
        return (
            Some(outcome(
                "already_within",
                reason,
                before,
                false,
                0,
                0,
                Vec::new(),
                Vec::new(),
            )),
            None,
        );
    }

    let mut trimmed_accessory = 0_u32;
    let mut trimmed_essential = 0_u32;
    let mut removed_exercises: Vec<String> = Vec::new();
    let mut removed_slots: Vec<RemovedSlot> = Vec::new();
    // Accessory sets first, from the end of the template
    // backwards, one set at a time.
    for index in (0..items.len()).rev() {
        if estimate_minutes(input, items, kept) <= f64::from(target) {
            break;
        }
        if !kept[index] || items[index].essential {
            continue;
        }
        while items[index].sets > cfg.accessory_floor_sets
            && estimate_minutes(input, items, kept) > f64::from(target)
        {
            items[index].sets -= 1;
            trimmed_accessory += 1;
            if !items[index]
                .rationale_refs
                .iter()
                .any(|reference| reference == "MOD-TIME-001")
            {
                items[index].rationale_refs.push("MOD-TIME-001".to_string());
            }
        }
    }
    // Then remove non-essential exercises, never the last
    // remaining item.
    for index in (0..items.len()).rev() {
        if estimate_minutes(input, items, kept) <= f64::from(target) {
            break;
        }
        let remaining = kept.iter().filter(|keep| **keep).count();
        if kept[index] && !items[index].essential && remaining > 1 {
            removed_exercises.push(items[index].exercise_id.clone());
            removed_slots.push(RemovedSlot {
                slot_id: items[index].slot_id.clone(),
                exercise_id: items[index].exercise_id.clone(),
            });
            trimmed_accessory += items[index].sets;
            kept[index] = false;
        }
    }
    // Finally essential sets to the main floor, never removing
    // the exercise.
    for index in (0..items.len()).rev() {
        if estimate_minutes(input, items, kept) <= f64::from(target) {
            break;
        }
        if !kept[index] || !items[index].essential {
            continue;
        }
        while items[index].sets > cfg.main_lift_floor_sets
            && estimate_minutes(input, items, kept) > f64::from(target)
        {
            items[index].sets -= 1;
            trimmed_essential += 1;
            if !items[index]
                .rationale_refs
                .iter()
                .any(|reference| reference == "MOD-TIME-001")
            {
                items[index].rationale_refs.push("MOD-TIME-001".to_string());
            }
        }
    }

    let after = estimate_minutes(input, items, kept);
    let (status, reason) = if after <= f64::from(target) {
        (
            "applied",
            format!(
                "estimated {} -> {} min; target {target} min",
                trim_num(before),
                trim_num(after)
            ),
        )
    } else {
        (
            "partial",
            format!(
                "floors reached at an estimated {} min; target {target} min",
                trim_num(after)
            ),
        )
    };
    let message = if status == "applied" {
        let mut removed: Vec<String> = Vec::new();
        if trimmed_accessory > 0 {
            removed.push(format!("{trimmed_accessory} accessory set(s)"));
        }
        if trimmed_essential > 0 {
            removed.push(format!("{trimmed_essential} main-lift set(s)"));
        }
        if !removed_exercises.is_empty() {
            removed.push(format!("removed {}", removed_exercises.join(", ")));
        }
        format!(
            "MOD-TIME-001: {reason}; {}load and RIR unchanged",
            if removed.is_empty() {
                String::new()
            } else {
                format!("removed {}; ", removed.join(" and "))
            }
        )
    } else {
        format!(
            "MOD-TIME-001: {reason}; main lifts preserved, every set left is \
             at its floor; load and RIR unchanged"
        )
    };
    (
        Some(outcome(
            status,
            reason,
            after,
            true,
            trimmed_accessory,
            trimmed_essential,
            removed_exercises,
            removed_slots,
        )),
        Some(Warning {
            code: "time_fit".to_string(),
            message,
            slot_id: None,
        }),
    )
}

/// Resize structured groups to the final set count after the
/// fit cuts, as finalisation did: back-offs take `sets - 1`;
/// one set left keeps the top set alone when protected (the
/// summary follows it), or clears the structure when not.
/// Returns the finalisation warning when the protected summary
/// actually changed.
#[must_use]
pub fn resize_top_set_groups(items: &mut [FitItem], protect: bool) -> Vec<Warning> {
    let mut warnings: Vec<Warning> = Vec::new();
    for item in items.iter_mut() {
        if !item.groups_applied() {
            continue;
        }
        let Some(block) = item.top_set.as_mut() else {
            continue;
        };
        let grouped: u32 = block
            .top_set
            .iter()
            .chain(&block.back_offs)
            .map(|group| group.sets)
            .sum();
        // Nothing was cut; a kept shape may hold several back-off groups.
        if grouped == item.sets {
            continue;
        }
        if item.sets < 2 {
            if !protect {
                block.status = TopSetStatus::Fallback;
                block.reason = Some("fewer_than_two_sets".to_string());
                block.top_set = None;
                block.back_offs = Vec::new();
                continue;
            }
            let Some(top) = block.top_set.clone() else {
                continue;
            };
            if item.load_kg != top.load_kg || item.effective_rir != top.rir {
                warnings.push(Warning {
                    code: "top_set_resize".to_string(),
                    message: format!(
                        "top set for {}: only one set remains; kept the top set",
                        item.exercise_id
                    ),
                    slot_id: Some(item.slot_id.clone()),
                });
            }
            item.sets = 1;
            item.load_kg = top.load_kg;
            item.effective_rir = top.rir;
            block.back_offs = Vec::new();
            continue;
        }
        if let Some(back_off) = block.back_offs.last_mut() {
            back_off.sets = item.sets - 1;
        }
    }
    warnings
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::test_support::{input, rir};

    fn fit_item(exercise_id: &str, essential: bool, sets: u32) -> FitItem {
        FitItem {
            slot_id: exercise_id.to_string(),
            exercise_id: exercise_id.to_string(),
            essential,
            pattern: Some("squat".to_string()),
            power: false,
            sets,
            rest_seconds: Some(120),
            reps_low: 5,
            effective_rir: Some(rir(2)),
            load: FitLoad::Positive(Some(100.0)),
            load_kg: Some(100.0),
            cumulative_factor: 1.0,
            rounding_increment_kg: 2.5,
            top_set: None,
            warmup_count: 0,
            spinal_cost: Some(0.0),
            direct_erector: false,
            primary_compound: false,
            rir_window: None,
            dose: None,
            technique_ratio: 1.0,
            technique_factor: None,
            rationale_refs: Vec::new(),
        }
    }

    #[test]
    fn cut_sets_keep_groups_consistent() {
        let group = |sets| crate::output::SetGroup {
            sets,
            reps_low: 5,
            reps_high: 5,
            rir: Some(rir(2)),
            load_kg: Some(100.0),
        };
        let structured = |sets| {
            let mut item = fit_item("squat", true, sets);
            item.top_set = Some(TopSetBlock {
                status: TopSetStatus::Applied,
                reason: None,
                top_set: Some(group(1)),
                back_offs: vec![group(3)],
            });
            item
        };
        let grouped = |item: &FitItem| {
            let block = item.top_set.as_ref().expect("structured");
            block
                .top_set
                .iter()
                .chain(&block.back_offs)
                .map(|g| g.sets)
                .sum::<u32>()
        };
        for sets in [1, 2, 3] {
            let mut items = vec![structured(sets)];
            let _ = resize_top_set_groups(&mut items, true);
            assert_eq!(grouped(&items[0]), sets);
        }
    }

    #[test]
    fn technique_caps_compares_and_floors() {
        let mut doc = input();
        doc.session_fit.technique.requested = true;
        let mut items = vec![fit_item("squat_main", true, 3), fit_item("row", false, 3)];
        let (outcome, warning) = apply_technique(&doc, &mut items);
        let outcome = outcome.unwrap();
        assert_eq!(outcome.status, "applied");
        assert_eq!(outcome.changed, vec!["squat_main".to_string()]);
        assert_eq!(items[0].load_kg, Some(90.0));
        assert_eq!(items[0].effective_rir, Some(rir(3)));
        assert_eq!(items[0].technique_factor, Some(0.90));
        assert_eq!(items[1].load_kg, Some(100.0));
        assert!(warning
            .unwrap()
            .message
            .starts_with("MOD-TECH-001: user-declared technique throttle;"));

        // Already reduced below the multiplier: no second cut,
        // RIR floor still binds.
        items[0].cumulative_factor = 0.85;
        items[0].load_kg = Some(85.0);
        items[0].effective_rir = Some(rir(2));
        let (outcome, _) = apply_technique(&doc, &mut items);
        let outcome = outcome.unwrap();
        assert_eq!(items[0].load_kg, Some(85.0));
        assert_eq!(items[0].effective_rir, Some(rir(3)));
        assert_eq!(outcome.changed, vec!["squat_main".to_string()]);
    }

    #[test]
    fn technique_no_match_and_not_reducible() {
        let mut doc = input();
        doc.session_fit.technique.requested = true;
        doc.session_fit.technique.include_main = false;
        doc.session_fit.technique.patterns = Some(vec!["hinge".to_string()]);
        doc.session_fit.technique.pattern_note = serde_json::json!("hinge");
        let mut items = vec![fit_item("squat_main", true, 3)];
        let (outcome, _) = apply_technique(&doc, &mut items);
        assert_eq!(outcome.unwrap().status, "no_match");

        // Bodyweight-total main work: RIR floor only, named.
        doc.session_fit.technique.include_main = true;
        doc.session_fit.technique.patterns = None;
        doc.session_fit.technique.pattern_note = serde_json::Value::Null;
        items[0].load = FitLoad::BodyweightTotalZero;
        items[0].load_kg = Some(0.0);
        items[0].effective_rir = Some(rir(3));
        let (outcome, _) = apply_technique(&doc, &mut items);
        let outcome = outcome.unwrap();
        assert_eq!(outcome.status, "not_applicable");
        assert_eq!(outcome.load_not_reducible, vec!["squat_main".to_string()]);
    }

    #[test]
    fn minimum_tiers_and_gate() {
        let mut doc = input();
        doc.session_fit.minimum.requested = true;
        doc.session_fit.minimum.target_minutes = Some(30);
        let mut items = vec![
            fit_item("main_lift", true, 5),
            fit_item("accessory_a", false, 3),
            fit_item("accessory_b", false, 3),
        ];
        for item in &mut items {
            item.rest_seconds = Some(180);
        }
        let mut kept = vec![true; 3];
        let (outcome, _) = apply_minimum(&doc, &mut items, &mut kept);
        let outcome = outcome.unwrap();
        assert!(outcome.applied);
        assert_eq!(items[0].sets, 5);
        assert!(outcome.after_minutes.unwrap() <= 30.0);

        // Unknown load: gate refusal, smaller note shape.
        items[1].load = FitLoad::Unknown("no working history for accessory_a".to_string());
        items[1].load_kg = None;
        let mut kept = vec![true; 3];
        let (outcome, warning) = apply_minimum(&doc, &mut items, &mut kept);
        let outcome = outcome.unwrap();
        assert_eq!(outcome.status, "unavailable");
        assert!(outcome.before_minutes.is_none());
        assert!(warning
            .unwrap()
            .message
            .contains("NO_LOAD:accessory_a:no working history"));
    }

    #[test]
    fn minimum_trims_exercise_by_exercise_not_round_robin() {
        // Owner decision 2026-12-30: concentrate the cut on the
        // last exercises to zero/gone; earlier accessories keep
        // their planned dose.
        let mut doc = input();
        doc.session_fit.minimum.requested = true;
        doc.session_fit.minimum.target_minutes = Some(30);
        let mut items = vec![
            fit_item("main_lift", true, 5),
            fit_item("accessory_a", false, 3),
            fit_item("accessory_b", false, 3),
            fit_item("accessory_c", false, 3),
            fit_item("accessory_d", false, 3),
        ];
        items[0].rest_seconds = Some(180);
        for item in &mut items[1..] {
            item.rest_seconds = Some(90);
        }
        let mut kept = vec![true; 5];
        let (outcome, _) = apply_minimum(&doc, &mut items, &mut kept);
        let outcome = outcome.unwrap();
        assert_eq!(outcome.status, "applied");
        assert_eq!(kept, vec![true, true, true, false, false]);
        assert_eq!(items[1].sets, 3);
        assert_eq!(items[2].sets, 3);
        assert_eq!(
            outcome.removed_exercises,
            Some(vec!["accessory_d".to_string(), "accessory_c".to_string()])
        );
        assert_eq!(outcome.removed_sets, Some(6));

        // Stops mid-exercise when the target is met.
        doc.session_fit.minimum.target_minutes = Some(38);
        let mut items = vec![
            fit_item("main_lift", true, 5),
            fit_item("accessory_a", false, 3),
            fit_item("accessory_b", false, 3),
            fit_item("accessory_c", false, 3),
            fit_item("accessory_d", false, 3),
        ];
        items[0].rest_seconds = Some(180);
        for item in &mut items[1..] {
            item.rest_seconds = Some(90);
        }
        let mut kept = vec![true; 5];
        let (outcome, _) = apply_minimum(&doc, &mut items, &mut kept);
        let outcome = outcome.unwrap();
        assert!(kept.iter().all(|keep| *keep));
        assert_eq!(items[4].sets, 1);
        assert_eq!(outcome.removed_sets, Some(2));
        assert_eq!(
            items[4]
                .rationale_refs
                .iter()
                .filter(|reference| *reference == "MOD-MIN-001")
                .count(),
            1
        );
    }

    #[test]
    fn explicit_accessory_shape_already_short_has_no_warning() {
        // Schema v24: the shaped session already fits its target,
        // so the core trim is a no-op with no warning, and an
        // unknown load (an item issue downstream) does not turn
        // the requested shape into an unavailable minimum.
        let mut doc = input();
        doc.session_fit.minimum.requested = true;
        doc.session_fit.minimum.target_minutes = Some(30);
        doc.session_fit.minimum.accessories_only = true;
        let mut items = vec![fit_item("accessory_a", false, 3)];
        items[0].rest_seconds = Some(90);
        items[0].load = FitLoad::Unknown("no working history".to_string());
        items[0].load_kg = None;
        let mut kept = vec![true];
        let (outcome, warning) = apply_minimum(&doc, &mut items, &mut kept);
        let outcome = outcome.unwrap();
        assert_eq!(outcome.status, "already_short");
        assert!(outcome.accessories_only);
        assert!(warning.is_none());
        assert_eq!(items[0].sets, 3);
    }

    #[test]
    fn time_fit_order_partial_and_unknown_load() {
        let mut doc = input();
        doc.session_fit.time_fit.target_minutes = 20;
        let mut items = vec![
            fit_item("main_lift", true, 5),
            fit_item("accessory_a", false, 3),
            fit_item("accessory_b", false, 3),
        ];
        items[0].rest_seconds = Some(180);
        let mut kept = vec![true; 3];
        let (outcome, _) = apply_time_fit(&doc, &mut items, &mut kept);
        let outcome = outcome.unwrap();
        assert_eq!(outcome.status, "applied");
        assert_eq!(items[0].sets, 5);
        assert_eq!(outcome.trimmed_essential_sets, 0);

        // Floors can leave a partial result; main lift kept.
        doc.session_fit.time_fit.target_minutes = 1;
        let mut items = vec![fit_item("main_lift", true, 5)];
        items[0].rest_seconds = Some(180);
        let mut kept = vec![true];
        let (outcome, _) = apply_time_fit(&doc, &mut items, &mut kept);
        let outcome = outcome.unwrap();
        assert_eq!(outcome.status, "partial");
        assert!(outcome.applied);
        assert!(!outcome.target_met);
        assert_eq!(items[0].sets, 2);
        assert!(kept[0]);

        // Unknown load does not disable the ceiling: the fit
        // still judges the estimate (here already at floors, so
        // partial again rather than unavailable).
        items[0].load = FitLoad::Unknown("no basis".to_string());
        items[0].load_kg = None;
        let (outcome, _) = apply_time_fit(&doc, &mut items, &mut kept);
        assert_eq!(outcome.unwrap().status, "partial");
        assert_eq!(items[0].sets, 2);
    }
}

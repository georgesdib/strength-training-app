//! Programme shaping owned by the core (issue #96): DUP (weekly
//! undulation) final-scheme resolution, the under-MEV accessory-set
//! obligation, (schema v7, PR A) the injury-ceiling / per-lift /
//! deload load-reduction arithmetic, and (schema v8, PR B) the
//! back-flare effort hold / erector-dose ceiling, the automatic
//! load-stack cap, and the exposure/MRV/spinal trims.
//!
//! DUP: the adapter resolves the YAML cycle + block anchor into a
//! per-slot scheme/fallback/exclusion fact (`input::DupSlot`); the
//! core applies it to the *chosen* candidate, so loads, top-set
//! groups, warm-ups, volume and time all see the final reps. Power
//! slots and forced substitution slots carry no `dup` fact and are
//! untouched. Sets/RIR/rest never move under DUP.
//!
//! Under-MEV: the adapter supplies multi-week landmark facts; the
//! core treats each `under` group as a hard obligation during
//! evaluation — the first eligible non-essential assignment in the
//! group (template order) gains `add_sets` sets, and those sets count in the volume ledger,
//! band gate, role-quality volume classes, injury load and time
//! estimate exactly like template sets. A group that cannot receive
//! its set is recorded with its reason (`injury`,
//! `no_eligible_accessory`, `time_target`):
//! the obligation is documented when blocked, never silently
//! dropped and never allowed to make the session infeasible —
//! safety (injury) and the session time target outrank added
//! volume, (MOD-VOL-002). The obligation is
//! discharged once, in the core, so nothing can add the set
//! twice.
//!
//! Neither DUP nor under-MEV warnings count in the quality key's
//! warning component: both are programme facts the athlete always
//! uses, not defects an assignment should be ranked down for
//! (a maximal-hinge warning must not steer selection away from the
//! hinge main lift the plan prescribes). Load-reduction warnings
//! likewise sit outside the key: the ceiling, per-lift step and
//! deload are applied to the winner only, never selection criteria.

use crate::evaluator::EPSILON;
use crate::input::{
    BackFlarePolicy, Candidate, ContinuityBand, ContinuityBandStatus, ContinuityCalibration,
    DoseCeiling, ExposureSignal, FlareSeverity, LandmarkStatus, LoadFactKind, ResolverInput,
    SlotInput,
};
use crate::loads::{epley_denominator, epley_fraction};
use crate::output::{
    BackFlareOutcome, ContinuityBandOutcome, ContinuityBandOutcomes, ContinuityItemOutcome,
    ContinuityOutcome, DupApplied, ExposureTrimOutcome, FlareState, LoadStackOutcome, MrvReduction,
    MrvTrimOutcome, RemovedSlot, SpinalTrimOutcome, SpinalWeekOutcome, TrimOutcome, UnderMevBlock,
    UnderMevInjuryBlock, UnderMevOutcome, UndulationOutcome, Warning,
};
use crate::rir::WorkingRir;
use crate::role_quality::Chosen;

/// Final DUP scheme for a chosen candidate: name and rep range, or
/// `None` when DUP does not apply to the slot. The fallback applies
/// exactly when the plan scheme excludes the exercise and no
/// configured override re-allows it.
#[must_use]
pub fn final_scheme(slot: &SlotInput, candidate: &Candidate) -> Option<(String, u32, u32, bool)> {
    let dup = slot.dup.as_ref()?;
    if slot.scheme.power {
        // Defensive: the exporter never attaches DUP to power work
        // (DEC-POWER-01); a hand-built document that does is read
        // the same way rather than undulating quality work.
        return None;
    }
    let excluded = dup
        .excluded_exercise_ids
        .iter()
        .any(|id| id == &candidate.exercise_id)
        && !dup
            .override_exercise_ids
            .iter()
            .any(|id| id == &candidate.exercise_id);
    if excluded {
        Some((
            dup.fallback_name.clone(),
            dup.fallback_reps_low,
            dup.fallback_reps_high,
            true,
        ))
    } else {
        Some((dup.scheme_name.clone(), dup.reps_low, dup.reps_high, false))
    }
}

/// Final rep range for a chosen candidate: DUP reps when DUP
/// applies, else the template scheme reps.
#[must_use]
pub fn final_reps(slot: &SlotInput, candidate: &Candidate) -> (u32, u32) {
    final_scheme(slot, candidate).map_or(
        (slot.scheme.reps_low, slot.scheme.reps_high),
        |(_, low, high, _)| (low, high),
    )
}

/// DUP diagnostics + warnings for the winning assignment. Warning
/// messages use the documented wording (DEC-RESOLVER-04):
/// maximal-hinge warnings first (template order), then the DUP week
/// line. `None` outcome when no session plan was supplied.
#[must_use]
pub fn undulation_outcome(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
) -> (Option<UndulationOutcome>, Vec<Warning>) {
    let Some(facts) = &input.resolved_undulation else {
        return (None, Vec::new());
    };
    let mut applied = Vec::new();
    let mut warnings = Vec::new();
    for chosen in assignment {
        let Some((name, reps_low, reps_high, fallback_used)) =
            final_scheme(chosen.slot, chosen.candidate)
        else {
            continue;
        };
        let Some(dup) = chosen.slot.dup.as_ref() else {
            continue;
        };
        if !fallback_used
            && dup
                .warning_exercise_ids
                .iter()
                .any(|id| id == &chosen.candidate.exercise_id)
        {
            warnings.push(Warning {
                code: "maximal_hinge".to_string(),
                message: format!(
                    "DEC-RESOLVER-04: maximal hinge allowed for {}; \
                     the ordinal spinal cap is load-blind, so treat the exposure with care",
                    chosen.candidate.exercise_id
                ),
                slot_id: Some(chosen.slot.id.clone()),
            });
        }
        applied.push(DupApplied {
            slot_id: chosen.slot.id.clone(),
            exercise_id: chosen.candidate.exercise_id.clone(),
            layer: dup.layer.clone(),
            scheme_name: name,
            reps_low,
            reps_high,
            fallback_used,
        });
    }
    let detail = facts
        .plan
        .iter()
        .map(|layer| format!("{} {}", layer.layer, layer.scheme_name))
        .collect::<Vec<_>>()
        .join(", ");
    warnings.push(Warning {
        code: "dup_week".to_string(),
        message: format!("DUP week {}: {detail}", facts.cycle_week),
        slot_id: None,
    });
    (
        Some(UndulationOutcome {
            cycle_week: facts.cycle_week,
            plan: facts.plan.clone(),
            applied,
        }),
        warnings,
    )
}

/// The under-MEV plan for one complete assignment: added sets per
/// assignment position plus the documented outcome. Computed inside
/// evaluation (search leaves included) so band/volume/time compare
/// the session that will actually be prescribed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UnderMevPlan {
    /// Added sets per assignment position (0 = none).
    pub added: Vec<u32>,
    /// Documented outcome for diagnostics/notes.
    pub outcome: UnderMevOutcome,
}

impl UnderMevPlan {
    fn none(len: usize) -> Self {
        Self {
            added: vec![0; len],
            outcome: UnderMevOutcome::default(),
        }
    }

    /// No additions, represented without a full-length zero vector.
    /// Safe for the search leaf key: `effective_sets` falls back to zero
    /// when no per-position addition is present.
    pub(crate) fn no_additions() -> Self {
        Self {
            added: Vec::new(),
            outcome: UnderMevOutcome::default(),
        }
    }

    /// Effective working sets at a position: template sets plus the
    /// under-MEV addition.
    #[must_use]
    pub fn effective_sets(&self, assignment: &[Chosen<'_>], position: usize) -> u32 {
        assignment[position].slot.scheme.sets + self.added.get(position).copied().unwrap_or(0)
    }
}

/// Minutes one added set costs on a slot, under the supplied time
/// constants (same arithmetic as the evaluator estimate).
fn added_minutes(input: &ResolverInput, slot: &SlotInput, add: u32) -> f64 {
    f64::from(add)
        * (input.settings.time.set_seconds + f64::from(slot.scheme.rest_seconds.unwrap_or(0)))
        / 60.0
}

/// Plan the under-MEV obligation for a complete assignment.
///
/// `base_estimate_minutes` is the evaluator time estimate *without*
/// additions; each accepted addition raises it, and an addition
/// that would push the estimate over the supplied time target is
/// blocked (`time_target`) instead of added — the session the
/// athlete asked for fits its target, and the shortfall is named.
/// Groups act in sorted order; only the first
/// eligible non-essential item in a group is considered (MOD-VOL-002).
#[must_use]
pub fn under_mev_plan(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    base_estimate_minutes: f64,
) -> UnderMevPlan {
    let cfg = &input.under_mev;
    if !cfg.enabled {
        return UnderMevPlan::none(assignment.len());
    }
    let mut under: Vec<&crate::input::UnderMevGroup> = cfg
        .groups
        .iter()
        .filter(|group| group.status == LandmarkStatus::Under)
        .collect();
    if under.is_empty() {
        return UnderMevPlan::none(assignment.len());
    }
    under.sort_by(|a, b| a.group.cmp(&b.group));

    let mut plan = UnderMevPlan::none(assignment.len());
    let mut estimate = base_estimate_minutes;
    for group in under {
        // Accessory first; main only when allowed and no accessory
        // in the group can take the set.
        let position = assignment
            .iter()
            .position(|chosen| {
                !chosen.slot.essential
                    && chosen.candidate.volume_target_key.as_deref() == Some(group.group.as_str())
            })
            .or_else(|| {
                if cfg.allow_main_top_up {
                    assignment.iter().position(|chosen| {
                        chosen.slot.essential
                            && chosen.candidate.volume_target_key.as_deref()
                                == Some(group.group.as_str())
                    })
                } else {
                    None
                }
            });
        let Some(position) = position else {
            plan.outcome.blocked.push(UnderMevBlock {
                group: group.group.clone(),
                reason: "no_eligible_accessory".to_string(),
                region: group.blocked_region.clone(),
            });
            continue;
        };
        if let Some(region) = &group.blocked_region {
            // Note contract: injury_blocked is recorded only
            // when an eligible accessory existed to receive the set.
            plan.outcome.injury_blocked.push(UnderMevInjuryBlock {
                key: group.group.clone(),
                region: region.clone(),
            });
            plan.outcome.blocked.push(UnderMevBlock {
                group: group.group.clone(),
                reason: "injury".to_string(),
                region: Some(region.clone()),
            });
            continue;
        }
        let chosen = &assignment[position];
        let add = cfg.add_sets;
        let cost = added_minutes(input, chosen.slot, add);
        if let Some(target) = input.constraints.time_target_minutes {
            if estimate + cost > f64::from(target) + crate::evaluator::EPSILON {
                plan.outcome.blocked.push(UnderMevBlock {
                    group: group.group.clone(),
                    reason: "time_target".to_string(),
                    region: None,
                });
                continue;
            }
        }
        estimate += cost;
        plan.added[position] += add;
        plan.outcome.applied = true;
        plan.outcome.changes.push(format!(
            "{}:{}+{}",
            group.group, chosen.candidate.exercise_id, add
        ));
        plan.outcome
            .exercise_ids
            .push(chosen.candidate.exercise_id.clone());
    }
    plan
}

/// Warnings for an under-MEV outcome (MOD-VOL-002):
/// `MOD-VOL-002` for additions, `MOD-INJURY-001` for injury blocks.
#[must_use]
pub fn under_mev_warnings(outcome: &UnderMevOutcome) -> Vec<Warning> {
    let mut warnings = Vec::new();
    if !outcome.changes.is_empty() {
        warnings.push(Warning {
            code: "under_mev_applied".to_string(),
            message: format!(
                "MOD-VOL-002: under-MEV accessory progression: {}",
                outcome.changes.join(", ")
            ),
            slot_id: None,
        });
    }
    if !outcome.injury_blocked.is_empty() {
        warnings.push(Warning {
            code: "under_mev_injury_blocked".to_string(),
            message: format!(
                "MOD-INJURY-001: no added volume on {}",
                outcome
                    .injury_blocked
                    .iter()
                    .map(|row| format!("{} ({})", row.key, row.region.replace('_', " ")))
                    .collect::<Vec<_>>()
                    .join(", ")
            ),
            slot_id: None,
        });
    }
    warnings
}

/// Optimistic managed-set addition for the search band bound: every
/// under group that is also a constrained volume group could add
/// `add_sets` managed sets, so the reachable band total is that
/// much higher than template sets alone suggest. Injury-blocked
/// groups can never add and are excluded; the low side needs no
/// adjustment because every addition can also be blocked.
#[must_use]
pub fn max_managed_added_sets(input: &ResolverInput) -> f64 {
    if !input.under_mev.enabled {
        return 0.0;
    }
    let constrained: Vec<&str> = input
        .constraints
        .volume
        .groups
        .iter()
        .map(|group| group.group.as_str())
        .collect();
    let groups = input
        .under_mev
        .groups
        .iter()
        .filter(|group| {
            group.status == LandmarkStatus::Under
                && group.blocked_region.is_none()
                && constrained.contains(&group.group.as_str())
        })
        .count();
    #[allow(clippy::cast_precision_loss)]
    let groups = groups as f64;
    f64::from(input.under_mev.add_sets) * groups
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{DupSlot, Role, UnderMevGroup, UndulationFacts, UndulationLayer};
    use crate::test_support::{candidate, input, rir, slot};

    fn dup_slot() -> DupSlot {
        DupSlot {
            layer: "main".to_string(),
            scheme_name: "maximal".to_string(),
            reps_low: 1,
            reps_high: 3,
            fallback_name: "strength".to_string(),
            fallback_reps_low: 3,
            fallback_reps_high: 5,
            excluded_exercise_ids: vec!["rdl".to_string(), "trap_bar_deadlift".to_string()],
            override_exercise_ids: vec!["trap_bar_deadlift".to_string()],
            warning_exercise_ids: vec!["trap_bar_deadlift".to_string()],
            top_rir: Some(rir(1)),
            fallback_top_rir: Some(rir(2)),
        }
    }

    #[test]
    fn dup_final_scheme_fallback_override_and_power() {
        let mut main = slot("main", Role::Main, true, vec![]);
        main.dup = Some(dup_slot());
        // Excluded without override -> fallback reps.
        assert_eq!(
            final_scheme(&main, &candidate("rdl", "hinge")),
            Some(("strength".to_string(), 3, 5, true))
        );
        // Excluded but override-allowed -> plan scheme.
        assert_eq!(
            final_scheme(&main, &candidate("trap_bar_deadlift", "hinge")),
            Some(("maximal".to_string(), 1, 3, false))
        );
        // Not excluded -> plan scheme.
        assert_eq!(
            final_scheme(&main, &candidate("bench", "horizontal_push"))
                .map(|(_, low, high, _)| (low, high)),
            Some((1, 3))
        );
        // Power slots never undulate, even hand-built with a fact.
        let mut power = slot("power", Role::Power, false, vec![]);
        power.dup = Some(dup_slot());
        assert_eq!(final_scheme(&power, &candidate("jump", "power_jump")), None);
        assert_eq!(final_reps(&power, &candidate("jump", "power_jump")), (5, 8));
    }

    fn under_group(group: &str, blocked: Option<&str>) -> UnderMevGroup {
        UnderMevGroup {
            group: group.to_string(),
            mev: 6.0,
            average_sets: 3.0,
            weeks: 3,
            status: LandmarkStatus::Under,
            blocked_region: blocked.map(str::to_string),
        }
    }

    fn assignment_slots() -> (Vec<SlotInput>, Vec<Candidate>) {
        let main = slot("main", Role::Main, true, vec![]);
        let acc = slot("acc", Role::Accessory, false, vec![]);
        (
            vec![main, acc],
            vec![candidate("a", "squat"), candidate("row", "horizontal_pull")],
        )
    }

    #[test]
    fn under_mev_adds_to_first_accessory_and_documents_blocks() {
        let mut doc = input();
        doc.under_mev.enabled = true;
        doc.under_mev.add_sets = 1;
        doc.under_mev.groups = vec![
            under_group("horizontal_pull", None),
            under_group("core", None),
            under_group("squat", Some("low_back")),
        ];
        let (slots, candidates) = assignment_slots();
        let assignment: Vec<Chosen<'_>> = slots
            .iter()
            .zip(&candidates)
            .map(|(slot, candidate)| Chosen {
                slot,
                candidate,
                rank: 0,
            })
            .collect();
        let plan = under_mev_plan(&doc, &assignment, 30.0);
        assert_eq!(plan.added, vec![0, 1]);
        assert!(plan.outcome.applied);
        assert_eq!(plan.outcome.changes, vec!["horizontal_pull:row+1"]);
        // core: no accessory in group; squat: only the essential main
        // lift is in group, so no eligible accessory (and no
        // injury_blocked row without an accessory, per note contract).
        assert_eq!(plan.outcome.blocked.len(), 2);
        assert!(plan.outcome.injury_blocked.is_empty());
        let warnings = under_mev_warnings(&plan.outcome);
        assert_eq!(
            warnings[0].message,
            "MOD-VOL-002: under-MEV accessory progression: horizontal_pull:row+1"
        );
    }

    #[test]
    fn under_mev_main_top_up_only_when_allowed() {
        let (slots, candidates) = assignment_slots();
        let assignment: Vec<Chosen<'_>> = slots
            .iter()
            .zip(&candidates)
            .map(|(slot, candidate)| Chosen {
                slot,
                candidate,
                rank: 0,
            })
            .collect();
        // squat group has only the essential main: flag off blocks,
        // flag on adds the configured sets.
        let mut doc = input();
        doc.under_mev.enabled = true;
        doc.under_mev.groups = vec![under_group("squat", None)];
        assert_eq!(under_mev_plan(&doc, &assignment, 30.0).added, vec![0, 0]);
        doc.under_mev.allow_main_top_up = true;
        assert_eq!(under_mev_plan(&doc, &assignment, 30.0).added, vec![1, 0]);
    }

    #[test]
    fn under_mev_injury_and_time_blocks() {
        let (slots, candidates) = assignment_slots();
        let assignment: Vec<Chosen<'_>> = slots
            .iter()
            .zip(&candidates)
            .map(|(slot, candidate)| Chosen {
                slot,
                candidate,
                rank: 0,
            })
            .collect();

        // Injury block with an eligible accessory present.
        let mut doc = input();
        doc.under_mev.enabled = true;
        doc.under_mev.groups = vec![under_group("horizontal_pull", Some("shoulder"))];
        let plan = under_mev_plan(&doc, &assignment, 30.0);
        assert_eq!(plan.added, vec![0, 0]);
        assert_eq!(plan.outcome.injury_blocked.len(), 1);
        assert_eq!(plan.outcome.blocked[0].reason, "injury");
        assert_eq!(
            under_mev_warnings(&plan.outcome)[0].message,
            "MOD-INJURY-001: no added volume on horizontal_pull (shoulder)"
        );

        // Time target: base estimate already at target.
        let mut doc = input();
        doc.under_mev.enabled = true;
        doc.under_mev.groups = vec![under_group("horizontal_pull", None)];
        doc.constraints.time_target_minutes = Some(30);
        let plan = under_mev_plan(&doc, &assignment, 30.0);
        assert_eq!(plan.added, vec![0, 0]);
        assert_eq!(plan.outcome.blocked[0].reason, "time_target");

        // Disabled: no obligation, no outcome.
        let mut doc = input();
        doc.under_mev.groups = vec![under_group("horizontal_pull", None)];
        let plan = under_mev_plan(&doc, &assignment, 30.0);
        assert_eq!(plan.added, vec![0, 0]);
        assert!(!plan.outcome.applied);
    }

    #[test]
    fn undulation_outcome_warnings_shape() {
        let mut doc = input();
        doc.resolved_undulation = Some(UndulationFacts {
            cycle_week: 3,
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
        });
        let mut main = slot("main", Role::Main, true, vec![]);
        main.dup = Some(dup_slot());
        let cand = candidate("trap_bar_deadlift", "hinge");
        let assignment = vec![Chosen {
            slot: &main,
            candidate: &cand,
            rank: 0,
        }];
        let (outcome, warnings) = undulation_outcome(&doc, &assignment);
        let outcome = outcome.unwrap();
        assert_eq!(outcome.applied[0].scheme_name, "maximal");
        assert!(warnings[0]
            .message
            .starts_with("DEC-RESOLVER-04: maximal hinge allowed for trap_bar_deadlift"));
        assert_eq!(
            warnings[1].message,
            "DUP week 3: main maximal, accessory accessory"
        );
    }
}

// ---------------------------------------------------------------------------
// Load reduction: injury ceiling + per-lift adjustment + deload
// (schema v7, issue #96 PR A)
// ---------------------------------------------------------------------------

/// One winning slot after the core load-reduction arithmetic.
#[derive(Debug, Clone, PartialEq)]
#[allow(clippy::struct_excessive_bools)] // independent outcome flags, each read separately
pub struct ReducedSlot {
    /// Final prescribed sets (template + under-MEV, deload-reduced).
    pub sets: u32,
    /// Final effective RIR (scheme/modifiers, adjustment bump,
    /// deload add); `None` for power/quality work.
    pub effective_rir: Option<WorkingRir>,
    /// Adjusted e1RM after flare/continuity, the adjustment factor
    /// and the deload ratio, when a basis exists.
    pub adjusted: Option<crate::modifiers::Adjusted>,
    /// Provenance block emitted on the assignment.
    pub load_reduction: crate::output::LoadReduction,
    /// Per-lift note row for this item.
    pub per_lift: crate::output::PerLiftOutcome,
    /// The injury/per-lift stage reduced this item.
    pub reduced: bool,
    /// The per-lift step actually lowered the factor.
    pub lift_stepped: bool,
    pub deload_changed_sets: bool,
    pub deload_changed_load: bool,
    pub deload_rir_capped: bool,
    /// Final back-flare state (typed, schema v10).
    pub flare_state: FlareState,
    /// Erector-dose load ceiling when the dose branch ran.
    pub dose: Option<DoseCeiling>,
    /// The effort hold actually raised the RIR (top-set blocker).
    pub hold_raised: bool,
    /// The load-stack cap raised this item to the supplied floor.
    pub stack_capped: bool,
    /// Cumulative load factor recorded after
    /// every automatic reduction (schema v9): the technique
    /// throttle compares its multiplier against this, never
    /// multiplying on top of an already-stricter reduction.
    pub cumulative_factor: f64,
    /// Continuity decision for this item (schema v14), when its
    /// gap reached the short cut-point.
    pub continuity: Option<crate::modifiers::ContinuityDecision>,
    /// Continuity took a set because the load cannot shed
    /// (bodyweight work, factor below 1).
    pub bodyweight_set_loss: bool,
}

fn round4(value: f64) -> f64 {
    format!("{value:.4}").parse().unwrap_or(value)
}

fn round3(value: f64) -> f64 {
    // Format-then-parse so note rows round half-even at three
    // decimals (note contract), not half-away.
    format!("{value:.3}").parse().unwrap_or(value)
}

/// Neutral point of the per-lift component scale. Components are
/// constructed adapter-side on a 0..=1 scale whose midpoint is
/// neutral by construction (the YAML tolerances map a symmetric
/// deviation onto the full range), so the midpoint is the
/// scale's identity, not a tunable threshold: moving it would
/// redefine every component, not retune the trigger (that is
/// `lift_trigger_threshold`, supplied).
const COMPONENT_NEUTRAL: f64 = 0.5;

/// Signed per-lift adjustment + trigger from the component facts and
/// the supplied YAML weights/threshold/corroborating set. The
/// adjustment is the weighted mean of the present components'
/// deviations from neutral, so its scale does not change with how
/// many components happened to be present; RIR alone never triggers
/// because it is not in the corroborating set (YAML decides).
#[must_use]
pub fn lift_adjustment(
    components: &std::collections::BTreeMap<String, f64>,
    settings: &crate::input::LoadAdjustmentSettings,
) -> (f64, bool) {
    let mut total_weight = 0.0;
    let mut weighted = 0.0;
    for (name, value) in components {
        if let Some(weight) = settings.lift_weights.get(name) {
            total_weight += weight;
            weighted += weight * (value - COMPONENT_NEUTRAL);
        }
    }
    if total_weight <= 0.0 {
        return (0.0, false);
    }
    let adjustment = weighted / total_weight;
    let corroborated = settings
        .lift_corroborating
        .iter()
        .any(|name| components.contains_key(name));
    (
        adjustment,
        corroborated && adjustment <= settings.lift_trigger_threshold,
    )
}

/// Band factor/RIR bump for a ceiling score: the first YAML band
/// whose `min_score` the score reaches.
#[must_use]
pub fn factor_for(score: f64, settings: &crate::input::LoadAdjustmentSettings) -> (f64, u32) {
    for band in &settings.factor_bands {
        if score >= band.min_score {
            return (band.factor, band.rir_bump);
        }
    }
    settings
        .factor_bands
        .last()
        .map_or((1.0, 0), |band| (band.factor, band.rir_bump))
}

/// One step down the YAML factor ladder, never further and never up.
/// The RIR bump never decreases.
#[must_use]
pub fn step_down(
    factor: f64,
    rir_bump: u32,
    settings: &crate::input::LoadAdjustmentSettings,
) -> (f64, u32) {
    let ladder: Vec<(f64, u32)> = settings
        .factor_bands
        .iter()
        .map(|band| (band.factor, band.rir_bump))
        .collect();
    for (index, (band, _)) in ladder.iter().enumerate() {
        if (band - factor).abs() < EPSILON {
            return match ladder.get(index + 1) {
                Some((lower, lower_rir)) => (*lower, rir_bump.max(*lower_rir)),
                None => (*band, rir_bump),
            };
        }
    }
    for (band, band_rir) in &ladder {
        if *band < factor - EPSILON {
            return (*band, rir_bump.max(*band_rir));
        }
    }
    (factor, rir_bump)
}

/// Apply the injury ceiling, per-lift step and deload arithmetic to
/// one winning slot. `slot` is the effective slot (DUP reps,
/// under-MEV sets); `adjusted` is the flare/continuity output when
/// an e1RM basis exists.
///
/// Order is the methodology's: flare/continuity first, then the
/// injury/per-lift factor and RIR bump, then the deload as the most
/// restrictive single factor (never multiplied on top of an
/// already-stricter reduction). Selection never sees any of this —
/// these are load reducers, not choice criteria, and a deliberate
/// deload must not fight the volume band that chose the session.
#[must_use]
#[allow(clippy::too_many_lines)]
pub fn reduce_slot(
    input: &ResolverInput,
    slot: &SlotInput,
    candidate: &Candidate,
    adjusted: Option<crate::modifiers::Adjusted>,
) -> ReducedSlot {
    let settings = &input.settings.load_adjustment;
    let facts = &candidate.load_adjustment;
    let (lift_adj, lift_triggered) = lift_adjustment(&facts.lift_components, settings);
    let score = facts.injury_ceiling.min(1.0);
    let (band_factor, band_bump) = factor_for(score, settings);
    let (factor, rir_bump) = if lift_triggered {
        step_down(band_factor, band_bump, settings)
    } else {
        (band_factor, band_bump)
    };
    let lift_stepped = lift_triggered && factor < band_factor - EPSILON;
    let reduced = factor < 1.0 - EPSILON || rir_bump > 0;

    let mut rationale_refs: Vec<String> = Vec::new();
    if reduced {
        if facts.injury_ceiling < 1.0 {
            rationale_refs.push(format!("injury_ceiling:{:.2}", facts.injury_ceiling));
        }
        if lift_stepped {
            rationale_refs.push(format!("per_lift_adjustment:{lift_adj:+.3}"));
        }
    }

    // Continuity decision (schema v14): judged once from the gap
    // fact + calibration fact, shared with the e1RM modifier so
    // every load path gets the same band/factor/RIR headroom.
    let continuity = crate::modifiers::continuity_decision(
        candidate,
        &input.modifiers,
        &input.settings.modifiers,
    );
    let continuity_factor = continuity.map_or(1.0, |d| d.factor);
    if continuity.is_some() {
        rationale_refs.push("MOD-GAP-001".to_string());
    }

    // Base RIR: scheme plus flare/continuity on the e1RM-solved
    // path (the path whose load those modifiers scaled). An
    // adapter-supplied item still takes the continuity RIR
    // headroom — a return is easier whatever supplies the load —
    // but not the flare floor, which the back-flare hold stage
    // below owns for exactly the items the core modifier did not
    // cover. Power/quality work has no RIR to raise.
    // The typed fact is the authority: only an e1RM fact is
    // core-solved from a basis; every supplied shape scales its
    // validated base by the combined ratio instead.
    let core_solved = candidate.load_fact.kind == LoadFactKind::E1rm;
    let base_rir = if slot.scheme.power {
        None
    } else if core_solved {
        adjusted
            .as_ref()
            .and_then(|adj| crate::modifiers::effective_rir(slot.scheme.rir_low, adj))
            .or(slot.scheme.rir_low)
    } else {
        slot.scheme
            .rir_low
            .map(|rir| rir.saturating_add(continuity.map_or(0, |d| d.rir_add)))
    };
    let bumped_rir = base_rir.map(|rir| rir.saturating_add(rir_bump).min(settings.rir_cap));
    // Supplied loads start at the scheme RIR; continuity's RIR bump is
    // a target change, not part of the injury/per-lift re-solve ratio.
    // Effective RIR still carries continuity below.
    let injury_base_rir = slot.scheme.rir_low;
    let injury_bumped_rir =
        injury_base_rir.map(|rir| rir.saturating_add(rir_bump).min(settings.rir_cap));

    // Deload: scope + essential gate first; a local decision leaves
    // every item it does not name byte-identical.
    let deload_cfg = &input.deload.config;
    let decision = input
        .deload
        .derived
        .as_ref()
        .and_then(|derived| derived.applied.as_ref());
    let in_scope = decision.is_some_and(|d| {
        d.applies_to(&candidate.exercise_id) && (deload_cfg.include_essential || !slot.essential)
    });
    let pre_sets = slot.scheme.sets;
    // Bodyweight set loss (DEC-CONTINUITY-01): work that cannot
    // shed load loses a set instead when continuity reduces.
    // "Cannot shed" is judged from the supplied facts: taxonomy
    // bodyweight, no positive supplied base load to scale, and
    // not core-solved (a solved added load scales by the factor
    // itself). One set, floor one — a 1-set item stays at 1, the
    // RIR headroom still applies. Runs before deload/dose so
    // their floors and caps compose on the amended shape.
    let bodyweight_set_loss = continuity_factor < 1.0 - EPSILON
        && candidate.bodyweight
        && !candidate.load_fact.has_positive_base()
        && !core_solved;
    let mut sets = if bodyweight_set_loss {
        pre_sets.saturating_sub(1).max(1)
    } else {
        pre_sets
    };
    let continuity_sets = sets;
    let mut deload_ratio = 1.0;
    let mut deload_changed_sets = false;
    let mut deload_changed_load = false;
    let mut deload_rir_capped = false;
    let mut effective_rir = bumped_rir;
    // A frozen or catalogue decision reduces load only: the sets
    // and RIR it is asked to solve already carry the deload.
    let shape_in_scope = in_scope && !input.deload.load_only;
    if in_scope {
        if shape_in_scope {
            // One-way floor: a 1-set item stays at 1 even when the
            // configured floor is 2; the reduction never raises sets.
            sets = continuity_sets.min(
                deload_cfg
                    .minimum_sets
                    .max(continuity_sets.saturating_sub(deload_cfg.set_reduction)),
            );
            deload_changed_sets = sets != continuity_sets;
        }
        // Most restrictive single factor: compare the deload
        // multiplier with the cumulative factor already applied to
        // this item's load. On the e1RM path that is adjusted/basis
        // (flare/continuity + injury factor); on the supplied-load
        // path the injury factor and continuity factor scale
        // the validated supplied base load in the core (schema v15).
        let prior = if core_solved {
            match (&adjusted, &candidate.e1rm_basis) {
                (Some(adj), Some(basis)) if basis.kg > 0.0 => adj.e1rm_kg * factor / basis.kg,
                _ => factor,
            }
        } else {
            factor * continuity_factor
        }
        .max(EPSILON);
        if deload_cfg.load_multiplier < prior {
            deload_ratio = deload_cfg.load_multiplier / prior;
            deload_changed_load = candidate.loadable && !slot.scheme.power;
        }
        if let Some(rir) = effective_rir.filter(|_| shape_in_scope) {
            // Saturating add: a deload raises headroom within
            // the working scale, never onto the warm-up
            // sentinel. The capped flag still judges the
            // uncapped raise against the primary cap, so a
            // raise saturation absorbed at the top of the scale
            // is reported exactly as a cap-absorbed one is.
            let raised = rir.saturating_add(deload_cfg.rir_add);
            effective_rir = Some(if candidate.primary_compound {
                deload_rir_capped =
                    rir.get() + deload_cfg.rir_add > deload_cfg.primary_rir_cap.get();
                raised.min(deload_cfg.primary_rir_cap)
            } else {
                raised
            });
        }
        rationale_refs.push("MOD-DELOAD-001".to_string());
    }

    // Back-flare stage (schema v8, PR B; DEC-BACK-03/DEC-SPINE-07):
    // after the injury/per-lift/deload reduction, as the flag-on
    // documented stage order. The effort hold floors RIR at the supplied
    // flare floor — the core flare modifier already floored
    // main/spinal items, so this binds exactly the items it did
    // not cover (essential support, high-fatigue work with no
    // spinal cost, mild-flare spinal accessories) and reviews the
    // rest unchanged, never a second cut. The dose ceiling caps
    // direct-erector sets/load on a full flare; a mild flare holds
    // effort only and leaves the dose alone.
    let mut flare_state = FlareState::None;
    let mut dose: Option<DoseCeiling> = None;
    let mut hold_raised = false;
    let mut hold_resolve_ratio = 1.0;
    if let Some(flare) = &input.back_flare {
        match candidate.back_flare_policy {
            BackFlarePolicy::Hold => {
                if let Some(rir) = effective_rir {
                    // Severity is the supplied judged fact; the
                    // recorded level is never compared (schema v10).
                    let floor = match flare.severity {
                        FlareSeverity::Mild => input.settings.modifiers.mild_flare_rir_floor,
                        FlareSeverity::Full | FlareSeverity::None => {
                            input.settings.modifiers.flare_rir_floor
                        }
                    };
                    if rir < floor {
                        let before_hold = injury_bumped_rir.unwrap_or(rir);
                        hold_resolve_ratio = epley_denominator(slot.scheme.reps_low, before_hold)
                            / epley_denominator(slot.scheme.reps_low, floor);
                        effective_rir = Some(floor);
                        hold_raised = true;
                        flare_state = FlareState::Hold;
                        rationale_refs.push("MOD-BACK-001".to_string());
                        if let Some(on) = &flare.on {
                            rationale_refs.push(format!("symptom:{on}"));
                        }
                    } else {
                        flare_state = FlareState::Reviewed;
                    }
                } else {
                    // Quality/power work carries no RIR to hold; the
                    // policy state stands, unreviewed by design.
                    flare_state = FlareState::Hold;
                }
            }
            BackFlarePolicy::Dose => {
                if flare.severity == FlareSeverity::Full {
                    let capped_sets = sets.min(flare.erector_sets);
                    // Typed ceiling: an added-load dose differs
                    // from bodyweight work by construction; no
                    // float equality decodes a sentinel.
                    let differs = capped_sets != sets
                        || !candidate.bodyweight
                        || matches!(flare.erector_dose, DoseCeiling::AddedKg { .. });
                    sets = capped_sets;
                    dose = Some(flare.erector_dose);
                    if differs {
                        flare_state = FlareState::Dose;
                        rationale_refs.push("MOD-BACK-001".to_string());
                        if let Some(on) = &flare.on {
                            rationale_refs.push(format!("symptom:{on}"));
                        }
                    } else {
                        flare_state = FlareState::Reviewed;
                    }
                } else {
                    flare_state = FlareState::Dose;
                }
            }
            BackFlarePolicy::None => {}
        }
    }

    // Automatic load-stack cap (schema v8, PR B): independent
    // safety cuts may not compound past the supplied floor. The
    // cumulative factor is the recorded one — for a
    // core-solved load, adjusted/basis (flare/continuity, injury
    // factor, deload ratio; decay is already in the basis); for an
    // supplied-base load fact, the decay factor (e1RM slots
    // with a basis only) times continuity, factor and deload
    // ratio (supplied bases take the continuity factor exactly
    // as core-solved loads do). The
    // effort hold does not move the factor (it re-solves at an
    // easier RIR), and a dose-capped item is exempt: the dose is
    // a ceiling, and raising it back to the floor would undo the
    // safety cut the cap exists to bound.
    let stack_floor = input.settings.modifiers.automatic_load_stack_floor;
    let cumulative = if core_solved {
        match (&adjusted, &candidate.e1rm_basis) {
            (Some(adj), Some(basis)) if basis.kg > 0.0 => {
                adj.e1rm_kg * factor * deload_ratio / basis.kg
            }
            _ => factor * deload_ratio,
        }
    } else {
        let builder_factor = if slot.scheme.load_source == crate::input::LoadSource::E1rm
            && candidate.e1rm_basis.is_some()
        {
            candidate.decay_factor
        } else {
            1.0
        };
        builder_factor * continuity_factor * factor * deload_ratio
    };
    let stack_capped = dose.is_none()
        && !slot.scheme.power
        && cumulative < stack_floor - EPSILON
        && cumulative > 0.0;
    let stack_raise = if stack_capped {
        rationale_refs.push("automatic_load_cap".to_string());
        stack_floor / cumulative
    } else {
        1.0
    };

    // Combined ratio for a supplied-base load fact: continuity,
    // the factor, the Epley re-solve ratio for the RIR bump at
    // final reps-low (the load that keeps the same e1RM at the
    // easier RIR), the deload ratio, the back-flare hold re-solve
    // ratio and the load-stack raise. Core-solved loads already
    // include all of it via the scaled adjusted e1RM and final
    // RIR; the core applies this ratio to the validated
    // supplied base itself (schema v15), so continuity enters
    // once and never twice and conversion never rescales.
    let resolve_ratio = match (injury_base_rir, injury_bumped_rir) {
        (Some(base), Some(bumped)) if rir_bump > 0 && bumped > base => {
            epley_denominator(slot.scheme.reps_low, base)
                / epley_denominator(slot.scheme.reps_low, bumped)
        }
        _ => 1.0,
    };
    let supplied_load_ratio = continuity_factor
        * factor
        * resolve_ratio
        * deload_ratio
        * hold_resolve_ratio
        * stack_raise;

    let adjusted = adjusted.map(|mut adj| {
        let scale = factor * deload_ratio * if core_solved { stack_raise } else { 1.0 };
        adj.e1rm_kg *= scale;
        adj.factor *= scale;
        if stack_capped && core_solved {
            adj.reasons
                .push(format!("load_stack_cap:floor{stack_floor:.3}"));
        }
        adj
    });

    ReducedSlot {
        sets,
        effective_rir,
        adjusted,
        load_reduction: crate::output::LoadReduction {
            injury_ceiling: facts.injury_ceiling,
            factor,
            rir_bump,
            lift_adjustment: lift_adj,
            lift_triggered,
            deload_applied: in_scope,
            deload_load_ratio: deload_ratio,
            supplied_load_ratio,
            technique_ratio: 1.0,
            technique_factor: None,
            continuity_band: continuity.map(|d| d.band),
            continuity_factor,
            continuity_calibrated: continuity.is_some_and(|d| d.calibrated),
            rationale_refs,
        },
        per_lift: crate::output::PerLiftOutcome {
            exercise_id: candidate.exercise_id.clone(),
            adjustment: round3(lift_adj),
            triggered: lift_triggered,
            components: facts
                .lift_components
                .iter()
                .map(|(name, value)| (name.clone(), round3(*value)))
                .collect(),
            n_sets: facts.lift_n_sets,
            last_date: facts.lift_last_date.clone(),
        },
        reduced,
        lift_stepped,
        deload_changed_sets,
        deload_changed_load,
        deload_rir_capped,
        flare_state,
        dose,
        hold_raised,
        stack_capped,
        cumulative_factor: if stack_capped {
            stack_floor
        } else {
            cumulative
        },
        continuity,
        bodyweight_set_loss,
    }
}

/// Warning for the injury/per-lift stage, in the documented
/// wording (RESOLVER-ALGORITHM.md). `None` when nothing was reduced.
#[must_use]
pub fn load_adjustment_warning(outcome: &crate::output::LoadAdjustmentOutcome) -> Option<Warning> {
    if !outcome.applied {
        return None;
    }
    let mut pieces: Vec<String> = Vec::new();
    if outcome.injury_ceiling_applied {
        pieces.push("injury ceiling applied".to_string());
    }
    if !outcome.lift_reduced.is_empty() {
        pieces.push(format!(
            "per-lift adjustment applied: {}",
            outcome.lift_reduced.join(", ")
        ));
    }
    Some(Warning {
        code: "load_adjustment".to_string(),
        message: format!("automatic load adjustment: {}", pieces.join("; ")),
        slot_id: None,
    })
}

/// Deload outcome for the winning assignment, or `None` when
/// no decision was applied. Structured facts only (schema
/// v23): the adapter composes the note/warning copy, so no
/// deload warning is emitted here.
#[must_use]
pub fn deload_outcome(
    input: &ResolverInput,
    reduced: &[ReducedSlot],
) -> Option<crate::output::DeloadOutcome> {
    let decision = input
        .deload
        .derived
        .as_ref()
        .and_then(|derived| derived.applied.as_ref())?;
    let cfg = &input.deload.config;
    Some(crate::output::DeloadOutcome {
        decision: decision.clone(),
        set_reduction: cfg.set_reduction,
        minimum_sets: cfg.minimum_sets,
        load_multiplier: cfg.load_multiplier,
        rir_add: cfg.rir_add,
        items_changed_sets: u32::try_from(reduced.iter().filter(|r| r.deload_changed_sets).count())
            .unwrap_or(u32::MAX),
        items_changed_loads: u32::try_from(
            reduced.iter().filter(|r| r.deload_changed_load).count(),
        )
        .unwrap_or(u32::MAX),
        rir_capped: u32::try_from(reduced.iter().filter(|r| r.deload_rir_capped).count())
            .unwrap_or(u32::MAX),
    })
}

/// Suggestion-only outcome. No arithmetic and no warning copy:
/// train as planned unless confirmed, worded adapter-side.
#[must_use]
pub fn deload_suggestion_outcome(
    input: &ResolverInput,
) -> Option<crate::output::DeloadSuggestionOutcome> {
    input
        .deload
        .derived
        .as_ref()
        .and_then(|derived| derived.suggestion.as_ref())
        .map(|suggestion| crate::output::DeloadSuggestionOutcome {
            suggestion: suggestion.clone(),
        })
}

/// Back-flare outcome + warning for the winning assignment, or
/// `(None, None)` when no flare was recorded. Warning copy is the
/// documented wording (MOD-BACK-001): held, erector
/// dose and reviewed-unchanged parts in that order.
#[must_use]
pub fn back_flare_outcome(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    reduced: &[ReducedSlot],
) -> (Option<BackFlareOutcome>, Option<Warning>) {
    let Some(flare) = &input.back_flare else {
        return (None, None);
    };
    let mut outcome = BackFlareOutcome::default();
    for (chosen, slot) in assignment.iter().zip(reduced) {
        let id = chosen.candidate.exercise_id.clone();
        if slot.hold_raised {
            outcome.held.push(id.clone());
        }
        if slot.flare_state == FlareState::Dose && slot.dose.is_some() {
            outcome.dose.push(id.clone());
        }
        if slot.flare_state == FlareState::Reviewed {
            outcome.reviewed_unchanged.push(id);
        }
    }
    let mut parts: Vec<String> = Vec::new();
    if !outcome.held.is_empty() {
        parts.push(format!("held {}", outcome.held.join(", ")));
    }
    if !outcome.dose.is_empty() {
        parts.push(format!("erector dose {}", outcome.dose.join(", ")));
    }
    if !outcome.reviewed_unchanged.is_empty() {
        parts.push(format!(
            "reviewed unchanged {}",
            outcome.reviewed_unchanged.join(", ")
        ));
    }
    let mild = flare.severity == FlareSeverity::Mild;
    let message = format!(
        "MOD-BACK-001: {}back flare (level {}, {}); {}",
        if mild { "mild " } else { "" },
        flare.level,
        flare.on.as_deref().unwrap_or(""),
        if parts.is_empty() {
            "no item needed a change".to_string()
        } else {
            parts.join("; ")
        }
    );
    (
        Some(outcome),
        Some(Warning {
            code: "back_flare".to_string(),
            message,
            slot_id: None,
        }),
    )
}

/// Load-stack cap outcome + warning. Warning copy is the documented
/// wording, percent from the supplied floor.
#[must_use]
pub fn load_stack_outcome(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    reduced: &[ReducedSlot],
) -> (LoadStackOutcome, Option<Warning>) {
    let floor = input.settings.modifiers.automatic_load_stack_floor;
    let capped: Vec<String> = assignment
        .iter()
        .zip(reduced)
        .filter(|(_, slot)| slot.stack_capped)
        .map(|(chosen, _)| chosen.candidate.exercise_id.clone())
        .collect();
    let warning = (!capped.is_empty()).then(|| Warning {
        code: "load_stack_cap".to_string(),
        message: format!(
            "automatic load stack capped at {:.0}% reduction: {}",
            (1.0 - floor) * 100.0,
            capped.join(", ")
        ),
        slot_id: None,
    });
    (LoadStackOutcome { floor, capped }, warning)
}

/// The documented band rows for one calibration: the single shape
/// the prescription note and the read-only report both render.
pub(crate) fn continuity_band_outcomes(
    calibration: &ContinuityCalibration,
    fixed_factor: impl Fn(ContinuityBand) -> f64,
) -> ContinuityBandOutcomes {
    let band_outcome = |band: ContinuityBand| {
        let estimate = calibration.bands.get(band);
        let fixed = fixed_factor(band);
        let applied = estimate.status == ContinuityBandStatus::Applied;
        ContinuityBandOutcome {
            band,
            n: estimate.n,
            // Note contract: median/CI at four decimals, per the
            // documented continuity note shape.
            median: estimate.median.map(round4),
            ci_low: estimate.ci_low.map(round4),
            ci_high: estimate.ci_high.map(round4),
            fixed,
            factor: if applied {
                estimate.factor.unwrap_or(fixed)
            } else {
                fixed
            },
            status: estimate.status,
            applied,
            reason: estimate.reason.clone(),
        }
    };
    ContinuityBandOutcomes {
        short: band_outcome(ContinuityBand::Short),
        medium: band_outcome(ContinuityBand::Medium),
        long: band_outcome(ContinuityBand::Long),
    }
}

/// Continuity outcome + MOD-GAP-001 warning (schema v14): band
/// rows from the calibration fact (effective factor = calibrated
/// when applied, else fixed) and the winning items continuity
/// amended, template order, judged before the trims. The warning
/// names each amended item's band/gap/factor so a calibrated
/// relaxation is as visible as a fixed reduction; no amended
/// item, no warning.
#[must_use]
pub fn continuity_outcome(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    reduced: &[ReducedSlot],
) -> (ContinuityOutcome, Option<Warning>) {
    let calibration = &input.modifiers.continuity_calibration;
    let settings = &input.settings.modifiers;
    let bands = continuity_band_outcomes(calibration, |band| {
        crate::modifiers::fixed_factor(band, settings)
    });
    let applied = bands.short.applied || bands.medium.applied || bands.long.applied;
    let items: Vec<ContinuityItemOutcome> = assignment
        .iter()
        .zip(reduced)
        .filter_map(|(chosen, slot)| {
            slot.continuity.map(|decision| ContinuityItemOutcome {
                slot_id: chosen.slot.id.clone(),
                exercise_id: chosen.candidate.exercise_id.clone(),
                band: decision.band,
                gap_days: decision.gap_days,
                factor: decision.factor,
                calibrated: decision.calibrated,
                rir_add: decision.rir_add,
                bodyweight_set_loss: slot.bodyweight_set_loss,
            })
        })
        .collect();
    let warning = (!items.is_empty()).then(|| {
        let amended: Vec<String> = items
            .iter()
            .map(|item| {
                let calibrated = if item.calibrated {
                    format!(
                        ", calibrated from {} returns (fixed {:.2})",
                        calibration.bands.get(item.band).n,
                        crate::modifiers::fixed_factor(item.band, settings)
                    )
                } else {
                    String::new()
                };
                let set_loss = if item.bodyweight_set_loss {
                    ", one set removed (bodyweight)"
                } else {
                    ""
                };
                format!(
                    "{} ({}-day {} gap, x{:.3}{calibrated}{set_loss})",
                    item.exercise_id,
                    item.gap_days,
                    item.band.as_str(),
                    item.factor
                )
            })
            .collect();
        Warning {
            code: "continuity".to_string(),
            message: format!(
                "MOD-GAP-001: return-after-gap continuity amended {}; RIR +{}",
                amended.join(", "),
                settings.continuity_rir_bump
            ),
            slot_id: None,
        }
    });
    (
        ContinuityOutcome {
            n_total: calibration.n_total,
            applied,
            confidence: calibration.confidence,
            note: "Fixed continuity remains the fallback; a calibrated factor is used only \
                   when the band has enough returns and a tight bootstrap interval."
                .to_string(),
            bands,
            items,
        },
        warning,
    )
}

/// One winning item as the trims see it: final sets after
/// DUP/under-MEV/deload/back-flare, before exposure/MRV/spinal.
#[derive(Debug, Clone, PartialEq)]
pub struct TrimItem {
    pub slot_id: String,
    pub exercise_id: String,
    pub essential: bool,
    pub volume_target_key: Option<String>,
    pub sets: u32,
    /// Per-exposure spinal base cost (0 = does not count).
    pub spinal_cost: Option<f64>,
    pub reps_low: u32,
    pub effective_rir: Option<WorkingRir>,
    /// Under-MEV added a set here: exposure trim skips it.
    pub under_mev_touched: bool,
}

/// Trim result: final sets per position, removed positions,
/// rationale refs to stamp per position, outcome and warnings.
#[derive(Debug, Clone, PartialEq)]
pub struct TrimResult {
    pub sets: Vec<u32>,
    pub removed: Vec<bool>,
    pub rationale_refs: Vec<Vec<String>>,
    pub outcome: TrimOutcome,
    pub warnings: Vec<Warning>,
}

pub(crate) fn band_factor(value: Option<f64>, bands: &[crate::input::BandFactor]) -> f64 {
    crate::evaluator::band_factor(value, bands)
}

/// One proposed-session item as the weekly spinal accounting reads
/// it: identity, final set count, planned intensity inputs and the
/// per-exposure base cost (`None`/zero = does not count).
#[derive(Debug, Clone, Copy)]
pub struct SpinalWeekItem<'a> {
    pub exercise_id: &'a str,
    pub sets: u32,
    pub reps_low: u32,
    pub effective_rir: Option<WorkingRir>,
    pub spinal_cost: Option<f64>,
}

/// Scaled weekly spinal exposure including a proposed session
/// (MOD-SPINE-001): prior cost plus one exposure per distinct
/// counting exercise, base cost scaled by the supplied set/intensity
/// band factors; planned intensity is the Epley ratio at final
/// reps/RIR. A later slot with the same exercise overwrites the
/// earlier exposure, as the exposure map has always read. This one
/// derivation judges the trim, the minimum-session executability
/// gate and the emitted session's final week fact (schema v27), so
/// the three can never disagree about what the week costs.
#[must_use]
pub fn spinal_week(input: &ResolverInput, items: &[SpinalWeekItem<'_>]) -> SpinalWeekOutcome {
    let spinal = &input.trims.spinal;
    let mut by_exercise: std::collections::BTreeMap<&str, f64> = std::collections::BTreeMap::new();
    for item in items {
        let contribution = match item.spinal_cost.filter(|cost| *cost > 0.0) {
            Some(base) => {
                let intensity = item
                    .effective_rir
                    .map(|rir| epley_fraction(item.reps_low, rir));
                base * band_factor(Some(f64::from(item.sets)), &spinal.set_factors)
                    * band_factor(intensity, &spinal.intensity_factors)
            }
            None => 0.0,
        };
        by_exercise.insert(item.exercise_id, contribution);
    }
    let mut mix: std::collections::BTreeMap<&str, u32> = std::collections::BTreeMap::new();
    for entry in &spinal.prior_mix {
        *mix.entry(entry.exercise_id.as_str()).or_insert(0) += entry.exposures;
    }
    for (exercise_id, contribution) in &by_exercise {
        if *contribution > 0.0 {
            *mix.entry(exercise_id).or_insert(0) += 1;
        }
    }
    SpinalWeekOutcome {
        week: spinal.week.clone(),
        cost: spinal.prior_cost + by_exercise.values().sum::<f64>(),
        cap: spinal.cap,
        mix: mix
            .into_iter()
            .map(|(exercise_id, exposures)| crate::input::SpinalMixEntry {
                exercise_id: exercise_id.to_string(),
                exposures,
            })
            .collect(),
    }
}

/// Apply the exposure, MRV and spinal trims to the winner, in the
/// documented order (RESOLVER-ALGORITHM.md). One-directional: only non-essential
/// sets/exposures are removed, never an essential lift, and the
/// spinal trim removes an exposure only while removal actually
/// reduces the week's scaled cost — if essential work carries the
/// overage, the veto stands and is named, not papered over by
/// deleting unrelated work (MOD-SPINE-001). Selection never saw
/// any of this; the ledger/time the caller emits describe the
/// trimmed session actually prescribed.
#[must_use]
#[allow(clippy::too_many_lines)]
#[allow(clippy::if_not_else)] // disabled-first follows the documented note shapes
pub fn apply_trims(input: &ResolverInput, items: &[TrimItem]) -> TrimResult {
    let mut sets: Vec<u32> = items.iter().map(|item| item.sets).collect();
    let mut removed = vec![false; items.len()];
    let mut refs: Vec<Vec<String>> = vec![Vec::new(); items.len()];
    let mut warnings: Vec<Warning> = Vec::new();

    // Exposure trim (MOD-EXP-001, opt-in): first eligible accessory
    // per high group, session budget, per-item cap and floor from
    // the supplied YAML guardrails. Under-MEV-touched and already
    // trimmed items are skipped.
    let exposure_facts = &input.trims.exposure;
    let exposure = if !exposure_facts.enabled {
        ExposureTrimOutcome {
            enabled: false,
            applied: false,
            signal: None,
            ratio: None,
            abstain: Vec::new(),
            reason: None,
            trimmed: Vec::new(),
            groups: Vec::new(),
        }
    } else if exposure_facts.signal != ExposureSignal::High {
        ExposureTrimOutcome {
            enabled: true,
            applied: false,
            signal: Some(exposure_facts.signal),
            ratio: exposure_facts.ratio,
            abstain: exposure_facts.abstain.clone(),
            reason: None,
            trimmed: Vec::new(),
            groups: Vec::new(),
        }
    } else {
        let mut trimmed: Vec<String> = Vec::new();
        let mut trimmed_rows: Vec<(String, u32)> = Vec::new();
        let mut budget = exposure_facts.max_sets_per_session;
        for group in &exposure_facts.groups {
            if group.signal != ExposureSignal::High || budget == 0 {
                continue;
            }
            for (position, item) in items.iter().enumerate() {
                if budget == 0 {
                    break;
                }
                if item.essential
                    || item.under_mev_touched
                    || trimmed.contains(&item.exercise_id)
                    || item.volume_target_key.as_deref() != Some(group.group.as_str())
                    || sets[position] <= exposure_facts.floor_sets
                {
                    continue;
                }
                let take = exposure_facts
                    .max_sets_per_item
                    .min(sets[position] - exposure_facts.floor_sets)
                    .min(budget);
                if take == 0 {
                    continue;
                }
                sets[position] -= take;
                refs[position].push("MOD-EXP-001".to_string());
                trimmed.push(item.exercise_id.clone());
                trimmed_rows.push((item.exercise_id.clone(), take));
                budget -= take;
                break;
            }
        }
        if trimmed.is_empty() {
            ExposureTrimOutcome {
                enabled: true,
                applied: false,
                signal: Some(ExposureSignal::High),
                ratio: exposure_facts.ratio,
                abstain: Vec::new(),
                reason: Some("no_eligible_accessory".to_string()),
                trimmed,
                groups: exposure_facts.groups.clone(),
            }
        } else {
            warnings.push(Warning {
                code: "exposure_trim".to_string(),
                message: format!(
                    "MOD-EXP-001: exposure ratio {:.2} is high; trimmed {}",
                    exposure_facts.ratio.unwrap_or(0.0),
                    trimmed_rows
                        .iter()
                        .map(|(id, take)| format!("{id} -{take}"))
                        .collect::<Vec<_>>()
                        .join(", ")
                ),
                slot_id: None,
            });
            ExposureTrimOutcome {
                enabled: true,
                applied: true,
                signal: Some(ExposureSignal::High),
                ratio: exposure_facts.ratio,
                abstain: Vec::new(),
                reason: None,
                trimmed,
                groups: exposure_facts.groups.clone(),
            }
        }
    };

    // MRV volume cap (MOD-VOL-001): per landmark group, prior
    // window sets plus this session, trim non-essential sets in
    // template order down to the MRV, never below one set. Group
    // order is first appearance in the session.
    let mrv_facts = &input.trims.mrv;
    let mrv = if !mrv_facts.enabled {
        MrvTrimOutcome {
            applied: false,
            reason: Some("cap_disabled".to_string()),
            reductions: Vec::new(),
            warning_count: 0,
        }
    } else {
        let mut group_order: Vec<&str> = Vec::new();
        for item in items {
            if let Some(key) = item.volume_target_key.as_deref() {
                if mrv_facts.groups.iter().any(|g| g.group == key) && !group_order.contains(&key) {
                    group_order.push(key);
                }
            }
        }
        let mut reductions: Vec<MrvReduction> = Vec::new();
        let mut changed_any = false;
        let mut cap_warnings: Vec<Warning> = Vec::new();
        for key in group_order {
            let Some(fact) = mrv_facts.groups.iter().find(|g| g.group == key) else {
                continue;
            };
            let indexes: Vec<usize> = items
                .iter()
                .enumerate()
                .filter(|(_, item)| item.volume_target_key.as_deref() == Some(key))
                .map(|(position, _)| position)
                .collect();
            let mut total: i64 = i64::from(fact.prior_sets)
                + indexes.iter().map(|&i| i64::from(sets[i])).sum::<i64>();
            let cap = i64::from(fact.mrv);
            if total <= cap {
                continue;
            }
            for &position in &indexes {
                if items[position].essential || total <= cap {
                    continue;
                }
                let cut = (i64::from(sets[position]) - 1).min(total - cap);
                if cut > 0 {
                    #[allow(clippy::cast_sign_loss, clippy::cast_possible_truncation)]
                    let cut = cut as u32;
                    sets[position] -= cut;
                    refs[position].push("MOD-VOL-001".to_string());
                    reductions.push(MrvReduction {
                        exercise_id: items[position].exercise_id.clone(),
                        sets_removed: cut,
                    });
                    changed_any = true;
                    total -= i64::from(cut);
                }
            }
            if total > cap {
                cap_warnings.push(Warning {
                    code: "volume_cap_over_mrv".to_string(),
                    message: format!(
                        "volume: {key} would reach {total} hard sets in 7 days, \
                         above MRV {}; no non-essential sets left to trim",
                        fact.mrv
                    ),
                    slot_id: None,
                });
            }
        }
        if changed_any {
            cap_warnings.push(Warning {
                code: "volume_cap".to_string(),
                message: "MOD-VOL-001: trimmed non-essential sets to stay at or \
                          below the configured MRV"
                    .to_string(),
                slot_id: None,
            });
        }
        let warning_count = u32::try_from(cap_warnings.len()).unwrap_or(u32::MAX);
        warnings.extend(cap_warnings);
        MrvTrimOutcome {
            applied: changed_any,
            reason: None,
            reductions,
            warning_count,
        }
    };

    // Spinal trim (MOD-SPINE-001): scaled weekly cost — prior cost
    // plus this session's exposures (base cost per distinct
    // exercise, set/intensity band factors from the rule params;
    // planned intensity is the Epley ratio at final reps/RIR).
    // Cheapest exposure first, then most sets: most work saved per
    // unit of spinal cost removed.
    let spinal_facts = &input.trims.spinal;
    let week_cost = |kept: &[bool], sets_now: &[u32]| -> f64 {
        let proposed: Vec<SpinalWeekItem<'_>> = items
            .iter()
            .enumerate()
            .filter(|(position, _)| kept[*position])
            .map(|(position, item)| SpinalWeekItem {
                exercise_id: item.exercise_id.as_str(),
                sets: sets_now[position],
                reps_low: item.reps_low,
                effective_rir: item.effective_rir,
                spinal_cost: item.spinal_cost,
            })
            .collect();
        spinal_week(input, &proposed).cost
    };
    let kept_all = vec![true; items.len()];
    let cost = week_cost(&kept_all, &sets);
    let spinal = if cost <= spinal_facts.cap {
        SpinalTrimOutcome {
            applied: false,
            week: spinal_facts.week.clone(),
            cost: Some(cost),
            cap: spinal_facts.cap,
            reason: None,
            removed: Vec::new(),
            removed_slots: Vec::new(),
            cost_before: None,
            cost_after: None,
        }
    } else {
        let mut candidates: Vec<(f64, std::cmp::Reverse<u32>, usize)> = items
            .iter()
            .enumerate()
            .filter(|(_, item)| !item.essential)
            .filter_map(|(position, item)| {
                item.spinal_cost
                    .filter(|cost| *cost > 0.0)
                    .map(|cost| (cost, std::cmp::Reverse(sets[position]), position))
            })
            .collect();
        candidates.sort_by(|a, b| {
            a.0.partial_cmp(&b.0)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then(a.1.cmp(&b.1))
                .then(a.2.cmp(&b.2))
        });
        if candidates.is_empty() {
            SpinalTrimOutcome {
                applied: false,
                week: spinal_facts.week.clone(),
                cost: Some(cost),
                cap: spinal_facts.cap,
                reason: Some("no_non_essential_spinal_work".to_string()),
                removed: Vec::new(),
                removed_slots: Vec::new(),
                cost_before: None,
                cost_after: None,
            }
        } else {
            let mut kept = kept_all.clone();
            let mut removed_ids: Vec<String> = Vec::new();
            let mut removed_slots: Vec<RemovedSlot> = Vec::new();
            let mut current = cost;
            for (_, _, position) in candidates {
                if current <= spinal_facts.cap {
                    break;
                }
                let mut trial = kept.clone();
                trial[position] = false;
                let trial_cost = week_cost(&trial, &sets);
                if trial_cost < current {
                    kept = trial;
                    removed[position] = true;
                    removed_ids.push(items[position].exercise_id.clone());
                    removed_slots.push(RemovedSlot {
                        slot_id: items[position].slot_id.clone(),
                        exercise_id: items[position].exercise_id.clone(),
                    });
                    current = trial_cost;
                }
            }
            if removed_ids.is_empty() {
                SpinalTrimOutcome {
                    applied: false,
                    week: spinal_facts.week.clone(),
                    cost: Some(cost),
                    cap: spinal_facts.cap,
                    reason: Some("essential_overage".to_string()),
                    removed: Vec::new(),
                    removed_slots: Vec::new(),
                    cost_before: None,
                    cost_after: None,
                }
            } else {
                warnings.push(Warning {
                    code: "spinal_trim".to_string(),
                    message: format!(
                        "MOD-SPINE-001: removed {} to keep the week within the \
                         spinal cap (cost {} -> {}, cap {})",
                        removed_ids.join(", "),
                        trim_num(cost),
                        trim_num(current),
                        trim_num(spinal_facts.cap)
                    ),
                    slot_id: None,
                });
                SpinalTrimOutcome {
                    applied: true,
                    week: spinal_facts.week.clone(),
                    cost: None,
                    cap: spinal_facts.cap,
                    reason: None,
                    removed: removed_ids,
                    removed_slots,
                    cost_before: Some(cost),
                    cost_after: Some(current),
                }
            }
        }
    };

    TrimResult {
        sets,
        removed,
        rationale_refs: refs,
        outcome: TrimOutcome {
            exposure,
            mrv,
            spinal,
        },
        warnings,
    }
}

/// `%g`-style formatting for warning copy: six significant
/// figures, trailing zeros dropped.
pub(crate) fn trim_num(value: f64) -> String {
    // Exact-zero check is the point: formatting, not a policy
    // comparison. Only a true zero renders as "0"; a tiny
    // nonzero value must keep its scientific form.
    #[allow(clippy::float_cmp)]
    if value == 0.0 {
        return "0".to_string();
    }
    // Six significant figures: format in scientific notation to
    // learn the decimal exponent, then render fixed or scientific
    // as `%g` chooses between them.
    let scientific = format!("{value:.5e}");
    let exponent: i32 = scientific
        .split('e')
        .nth(1)
        .and_then(|part| part.parse().ok())
        .unwrap_or(0);
    if (-4..6).contains(&exponent) {
        let decimals = usize::try_from(5 - exponent).unwrap_or(0);
        let text = format!("{value:.decimals$}");
        text.trim_end_matches('0').trim_end_matches('.').to_string()
    } else {
        let (mantissa, _) = scientific.split_once('e').unwrap_or((&scientific, ""));
        let mantissa = mantissa.trim_end_matches('0').trim_end_matches('.');
        format!("{mantissa}e{exponent:+03}")
    }
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod reduction_tests {
    use super::*;
    use crate::deload::{
        DeloadDecisionFacts, DeloadEvaluation, DeloadEvidence, DeloadSuggestionFacts,
        DeloadTrigger, DerivedDeload, ScheduledEvidence,
    };
    use crate::input::{E1rmBasis, Role};
    use crate::test_support::{candidate, input, rir, slot};
    use std::collections::BTreeMap;

    fn evidence() -> DeloadEvidence {
        DeloadEvidence::Scheduled(ScheduledEvidence {
            event_id: "scheduled:2026-12-01:2027-01-05".to_string(),
            schedule_anchor: "2026-12-01".to_string(),
            window_starts_on: "2027-01-05".to_string(),
            window_ends_on: "2027-01-11".to_string(),
            block_week: Some(6),
            every_weeks: 6,
            postponed_until: None,
            postponed_window_reached: false,
            deferred_pending: false,
            owner_decision: None,
            owner_decision_id: None,
            owner_decided_on: None,
            owner_reconsider_after: None,
        })
    }

    fn decision(scope: crate::input::DeloadScope, ids: Vec<&str>) -> DerivedDeload {
        DerivedDeload {
            applied: Some(DeloadDecisionFacts {
                trigger: DeloadTrigger::Scheduled,
                block_week: Some(6),
                scope,
                scope_source: crate::input::DeloadScopeSource::Mapped,
                attribution: Vec::new(),
                regions: vec!["shoulder".to_string()],
                patterns: Vec::new(),
                evidence: evidence(),
                policy: String::new(),
                exercise_ids: ids.iter().map(|id| (*id).to_string()).collect(),
                event_id: Some("scheduled:2026-12-01:2027-01-05".to_string()),
                schedule_anchor: Some("2026-12-01".to_string()),
                window_starts_on: Some("2027-01-05".to_string()),
                window_ends_on: Some("2027-01-11".to_string()),
                owner_decision: None,
                owner_decision_id: None,
                owner_decided_on: None,
                owner_reconsider_after: None,
            }),
            suggestion: None,
            scheduled: None,
            evaluation: DeloadEvaluation {
                status: "not_activated".to_string(),
                trigger: None,
                failures: Vec::new(),
                spinal: None,
                local: None,
                scheduled: None,
            },
            local_standing: crate::deload::LocalStanding {
                regions: Vec::new(),
                evaluation: crate::deload::LocalEvaluation {
                    status: "not_activated".to_string(),
                    regions: Vec::new(),
                    scope: "mapped".to_string(),
                    attribution_notes: Vec::new(),
                    failures: Vec::new(),
                },
            },
        }
    }

    fn basis(cand: &mut Candidate, kg: f64) {
        cand.load_fact.kind = crate::input::LoadFactKind::E1rm;
        cand.load_fact.unknown_reason = None;
        cand.e1rm_basis = Some(E1rmBasis {
            kg,
            quality: crate::input::E1rmQuality::Ok,
            age_days: Some(1),
            selector: crate::input::E1rmSelector::Median,
            reference: "set:s1/1".to_string(),
            source_sets: Some(1),
            decay_factor: 1.0,
            above_typical: None,
        });
    }

    #[test]
    fn ceiling_bands_and_lift_step_down() {
        let doc = input();
        let main = slot("main", Role::Main, true, vec![]);
        // Ceiling 0.60 -> band 0.95/+1; triggered lift steps to 0.90.
        let mut cand = candidate("bench", "horizontal_push");
        cand.load_adjustment.injury_ceiling = 0.60;
        cand.load_adjustment.lift_components =
            BTreeMap::from([("e1rm".to_string(), 0.1), ("rir".to_string(), 0.1)]);
        basis(&mut cand, 100.0);
        let adj =
            crate::modifiers::adjust(100.0, &main, &cand, &doc.modifiers, &doc.settings.modifiers);
        let reduced = reduce_slot(&doc, &main, &cand, Some(adj));
        assert!(reduced.load_reduction.lift_triggered);
        assert!(reduced.lift_stepped);
        assert_eq!(reduced.load_reduction.factor, 0.90);
        assert_eq!(reduced.load_reduction.rir_bump, 1);
        assert_eq!(reduced.effective_rir, Some(rir(3))); // scheme 2 + bump 1
        assert_eq!(reduced.adjusted.unwrap().e1rm_kg, 90.0);
        assert_eq!(
            reduced.load_reduction.rationale_refs,
            vec![
                "injury_ceiling:0.60".to_string(),
                format!(
                    "per_lift_adjustment:{:+.3}",
                    reduced.load_reduction.lift_adjustment
                ),
            ]
        );
        // RIR alone never triggers (not corroborating).
        let (adj_value, triggered) = lift_adjustment(
            &BTreeMap::from([("rir".to_string(), 0.0)]),
            &doc.settings.load_adjustment,
        );
        assert_eq!(adj_value, -0.5);
        assert!(!triggered);
        // Lowest band: triggered but no further step, no lift ref.
        let mut cand = candidate("bench", "horizontal_push");
        cand.load_adjustment.injury_ceiling = 0.30;
        cand.load_adjustment.lift_components = BTreeMap::from([("e1rm".to_string(), 0.0)]);
        let reduced = reduce_slot(&doc, &main, &cand, None);
        assert_eq!(reduced.load_reduction.factor, 0.85);
        assert_eq!(reduced.load_reduction.rir_bump, 2);
        assert!(!reduced.lift_stepped);
        assert_eq!(reduced.effective_rir, Some(rir(4))); // 2 + 2, at cap
    }

    #[test]
    fn deload_full_scope_most_restrictive_and_floor() {
        let mut doc = input();
        doc.deload.derived = Some(decision(crate::input::DeloadScope::Full, vec![]));
        let main = slot("main", Role::Main, true, vec![]);
        let mut cand = candidate("squat", "squat");
        cand.primary_compound = true;
        basis(&mut cand, 200.0);
        let adj =
            crate::modifiers::adjust(200.0, &main, &cand, &doc.modifiers, &doc.settings.modifiers);
        let reduced = reduce_slot(&doc, &main, &cand, Some(adj));
        assert_eq!(reduced.sets, 2); // 3 - 1, floor 2
        assert!(reduced.deload_changed_sets);
        assert!((reduced.load_reduction.deload_load_ratio - 0.90).abs() < 1e-9);
        assert_eq!(reduced.adjusted.unwrap().e1rm_kg, 180.0);
        assert_eq!(reduced.effective_rir, Some(rir(3)));
        assert!(reduced
            .load_reduction
            .rationale_refs
            .contains(&"MOD-DELOAD-001".to_string()));

        // Prior factor already stricter (ceiling 0.30 -> 0.85):
        // deload does not cut load again.
        let mut cand = candidate("squat", "squat");
        cand.primary_compound = true;
        cand.load_adjustment.injury_ceiling = 0.30;
        basis(&mut cand, 200.0);
        let adj =
            crate::modifiers::adjust(200.0, &main, &cand, &doc.modifiers, &doc.settings.modifiers);
        let reduced = reduce_slot(&doc, &main, &cand, Some(adj));
        assert_eq!(reduced.load_reduction.deload_load_ratio, 1.0);
        assert!(!reduced.deload_changed_load);
        assert_eq!(reduced.adjusted.unwrap().e1rm_kg, 170.0);
        // RIR: scheme 2 + bump 2 = 4, deload +1 capped at primary 4.
        assert_eq!(reduced.effective_rir, Some(rir(4)));
        assert!(reduced.deload_rir_capped);
    }

    #[test]
    fn deload_local_scope_and_essential_gate_leave_others_identical() {
        let mut doc = input();
        doc.deload.derived = Some(decision(crate::input::DeloadScope::Local, vec!["bench"]));
        let acc = slot("acc", Role::Accessory, false, vec![]);
        let cand = candidate("row", "horizontal_pull");
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        assert_eq!(reduced.sets, 3);
        assert_eq!(reduced.effective_rir, Some(rir(2)));
        assert!(!reduced.load_reduction.deload_applied);
        assert!(reduced.load_reduction.rationale_refs.is_empty());

        // Essential gate: include_essential false spares essential.
        doc.deload.config.include_essential = false;
        let main = slot("main", Role::Main, true, vec![]);
        let cand = candidate("bench", "horizontal_push");
        let reduced = reduce_slot(&doc, &main, &cand, None);
        assert_eq!(reduced.sets, 3);
        assert!(!reduced.load_reduction.deload_applied);
    }

    #[test]
    fn suggestion_is_recorded_without_arithmetic() {
        let mut doc = input();
        let mut derived = decision(crate::input::DeloadScope::Full, vec![]);
        derived.applied = None;
        derived.suggestion = Some(DeloadSuggestionFacts {
            trigger: DeloadTrigger::Scheduled,
            block_week: Some(6),
            applied: false,
            evidence: evidence(),
            event_id: Some("scheduled:2026-12-01:2027-01-05".to_string()),
            schedule_anchor: Some("2026-12-01".to_string()),
            window_starts_on: Some("2027-01-05".to_string()),
            window_ends_on: Some("2027-01-11".to_string()),
            owner_decision: None,
            owner_decision_id: None,
            owner_decided_on: None,
            owner_reconsider_after: None,
        });
        doc.deload.derived = Some(derived);
        let main = slot("main", Role::Main, true, vec![]);
        let cand = candidate("squat", "squat");
        let reduced = reduce_slot(&doc, &main, &cand, None);
        assert_eq!(reduced.sets, 3);
        assert_eq!(reduced.effective_rir, Some(rir(2)));
        // Structured outcome only: suggestion copy is adapter-side.
        let outcome = deload_suggestion_outcome(&doc).unwrap();
        assert!(!outcome.suggestion.applied);
        assert_eq!(outcome.suggestion.block_week, Some(6));
        assert!(deload_outcome(&doc, &[reduced]).is_none());
    }

    #[test]
    fn supplied_load_ratio_carries_factor_resolve_and_deload() {
        let mut doc = input();
        doc.deload.derived = Some(decision(crate::input::DeloadScope::Full, vec![]));
        let acc = slot("acc", Role::Accessory, false, vec![]);
        let mut cand = candidate("curl", "elbow_flexion");
        cand.load_adjustment.injury_ceiling = 0.60; // factor 0.95, bump 1
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        // prior 0.95 > 0.90, so deload ratio = 0.90/0.95; supplied
        // ratio = 0.95 * epley(5 reps, RIR 2->3) * 0.90/0.95.
        let expected = 0.90 * (1.0 + 7.0 / 30.0) / (1.0 + 8.0 / 30.0);
        assert!((reduced.load_reduction.supplied_load_ratio - expected).abs() < 1e-9);
        assert_eq!(reduced.effective_rir, Some(rir(4))); // 2 + 1 bump + 1 deload
    }

    #[test]
    fn supplied_load_continuity_rir_is_target_only() {
        let doc = input();
        let acc = slot("acc", Role::Accessory, false, vec![]);
        let mut cand = candidate("curl", "elbow_flexion");
        cand.load_adjustment.injury_ceiling = 0.60; // factor 0.95, bump 1
        cand.continuity = Some(crate::input::ContinuityAnchor {
            gap_days: Some(14),
            anchor_load_kg: None,
            anchor_e1rm_kg: None,
        });
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        // Continuity adds RIR (short, factor 1.0) but the supplied-load
        // injury re-solve still starts from the scheme RIR (2 -> 3);
        // effective RIR includes the continuity bump (2 + 1 + 1 = 4).
        let expected = 0.95 * (1.0 + 7.0 / 30.0) / (1.0 + 8.0 / 30.0);
        assert!((reduced.load_reduction.supplied_load_ratio - expected).abs() < 1e-9);
        assert_eq!(reduced.effective_rir, Some(rir(4)));
    }

    fn flare(level: u8) -> crate::input::BackFlareFacts {
        crate::input::BackFlareFacts {
            level,
            severity: if level == 1 {
                FlareSeverity::Mild
            } else {
                FlareSeverity::Full
            },
            on: Some("2027-01-03".to_string()),
            erector_sets: 3,
            erector_dose: DoseCeiling::Bodyweight,
        }
    }

    #[test]
    fn back_flare_hold_raises_reviews_and_mild_dose_untouched() {
        // Mild flare, essential support at RIR 1: hold raises to 2.
        let mut doc = input();
        doc.back_flare = Some(flare(1));
        let mut acc = slot("acc", Role::Accessory, true, vec![]);
        acc.scheme.rir_low = Some(rir(1));
        let mut cand = candidate("press", "horizontal_push");
        cand.back_flare_policy = BackFlarePolicy::Hold;
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        assert!(reduced.hold_raised);
        assert_eq!(reduced.effective_rir, Some(rir(2)));
        assert_eq!(reduced.flare_state, FlareState::Hold);
        assert!(reduced
            .load_reduction
            .rationale_refs
            .contains(&"MOD-BACK-001".to_string()));
        // Already at the floor: reviewed unchanged, no refs.
        acc.scheme.rir_low = Some(rir(2));
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        assert!(!reduced.hold_raised);
        assert_eq!(reduced.flare_state, FlareState::Reviewed);
        assert!(reduced.load_reduction.rationale_refs.is_empty());
        // Mild flare leaves the erector dose alone.
        let mut dose = candidate("extension", "erector_extension");
        dose.back_flare_policy = BackFlarePolicy::Dose;
        let reduced = reduce_slot(&doc, &acc, &dose, None);
        assert_eq!(reduced.flare_state, FlareState::Dose);
        assert_eq!(reduced.dose, None);
        assert_eq!(reduced.sets, 3);
    }

    #[test]
    fn back_flare_full_dose_caps_and_bodyweight_reviews() {
        let mut doc = input();
        doc.back_flare = Some(flare(2));
        let mut acc = slot("acc", Role::Accessory, false, vec![]);
        acc.scheme.sets = 5;
        let mut cand = candidate("extension", "erector_extension");
        cand.back_flare_policy = BackFlarePolicy::Dose;
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        assert_eq!(reduced.sets, 3);
        assert_eq!(reduced.dose, Some(DoseCeiling::Bodyweight));
        assert_eq!(reduced.flare_state, FlareState::Dose);
        // Bodyweight within the cap at added 0: reviewed.
        acc.scheme.sets = 3;
        cand.bodyweight = true;
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        assert_eq!(reduced.flare_state, FlareState::Reviewed);
        assert_eq!(reduced.dose, Some(DoseCeiling::Bodyweight));
    }

    #[test]
    fn load_stack_cap_raises_core_solved_and_supplied_dose_exempt() {
        // Ceiling 0.30 -> factor 0.85; deload most-restrictive does
        // not cut further; cumulative 0.85 stays above floor 0.80.
        // Continuity-style adjusted 0.90 x factor 0.85 = 0.765 < 0.80
        // binds: adjusted raised back to 0.80 x basis.
        let doc = input();
        let main = slot("main", Role::Main, true, vec![]);
        let mut cand = candidate("squat", "squat");
        cand.load_adjustment.injury_ceiling = 0.30;
        basis(&mut cand, 200.0);
        let mut adj =
            crate::modifiers::adjust(200.0, &main, &cand, &doc.modifiers, &doc.settings.modifiers);
        adj.e1rm_kg = 180.0;
        adj.factor = 0.90;
        let reduced = reduce_slot(&doc, &main, &cand, Some(adj));
        assert!(reduced.stack_capped);
        assert!((reduced.adjusted.unwrap().e1rm_kg - 160.0).abs() < 1e-9);
        assert!(reduced
            .load_reduction
            .rationale_refs
            .contains(&"automatic_load_cap".to_string()));
        // Supplied load: decay 0.90 x factor 0.85 = 0.765 binds via
        // the supplied ratio raise.
        let mut acc = slot("acc", Role::Accessory, false, vec![]);
        acc.scheme.load_source = crate::input::LoadSource::DoubleProgression;
        let mut supplied = candidate("row", "horizontal_pull");
        supplied.load_adjustment.injury_ceiling = 0.30;
        supplied.decay_factor = 0.90;
        basis(&mut supplied, 100.0);
        // A basis may exist as provenance; the load shape is the
        // supplied double-progression fact, not core-solved.
        supplied.load_fact = crate::input::LoadFact {
            kind: crate::input::LoadFactKind::DoubleProgression,
            base_load_kg: Some(50.0),
            prior_load_kg: Some(50.0),
            decision: Some(crate::input::ProgressionDecision::HoldLoad),
            evidence_ref: Some("set:synthetic/1".to_string()),
            unknown_reason: None,
        };
        // Double-progression builder factor is 1.0 (decay only on
        // e1RM slots), so cumulative is the factor alone: no cap.
        let reduced = reduce_slot(&doc, &acc, &supplied, None);
        assert!(!reduced.stack_capped);
        acc.scheme.load_source = crate::input::LoadSource::E1rm;
        // Not loadable: supplied-base load fact, decay counts.
        supplied.loadable = false;
        supplied.load_fact.kind = crate::input::LoadFactKind::NotLoadable;
        supplied.load_fact.decision = None;
        let reduced = reduce_slot(&doc, &acc, &supplied, None);
        assert!(reduced.stack_capped);
        // Dose-capped item exempt even when cumulative is deep.
        let mut doc = input();
        doc.back_flare = Some(flare(2));
        let mut dose = candidate("extension", "erector_extension");
        dose.back_flare_policy = BackFlarePolicy::Dose;
        dose.load_adjustment.injury_ceiling = 0.30;
        dose.decay_factor = 0.90;
        basis(&mut dose, 100.0);
        let reduced = reduce_slot(&doc, &acc, &dose, None);
        assert!(!reduced.stack_capped);
    }

    #[test]
    fn continuity_bodyweight_set_loss_and_supplied_factor() {
        let doc = input();
        let mut acc = slot("acc", Role::Accessory, false, vec![]);
        acc.scheme.load_source = crate::input::LoadSource::Bodyweight;
        // Medium gap, fixed x0.95: bodyweight work cannot shed
        // load, so it loses a set and takes the RIR headroom.
        let mut cand = candidate("pull_up", "vertical_pull");
        cand.bodyweight = true;
        cand.load_fact = crate::input::LoadFact {
            kind: crate::input::LoadFactKind::Bodyweight,
            base_load_kg: Some(0.0),
            prior_load_kg: None,
            decision: None,
            evidence_ref: None,
            unknown_reason: None,
        };
        cand.continuity = Some(crate::input::ContinuityAnchor {
            gap_days: Some(40),
            anchor_load_kg: None,
            anchor_e1rm_kg: None,
        });
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        assert_eq!(reduced.sets, 2);
        assert!(reduced.bodyweight_set_loss);
        assert_eq!(reduced.effective_rir, Some(rir(3)));
        assert_eq!(
            reduced.load_reduction.continuity_band,
            Some(ContinuityBand::Medium)
        );
        assert!((reduced.load_reduction.continuity_factor - 0.95).abs() < 1e-9);
        assert!(reduced
            .load_reduction
            .rationale_refs
            .contains(&"MOD-GAP-001".to_string()));
        // Short gap: RIR only, no set loss at the identity factor.
        cand.continuity = Some(crate::input::ContinuityAnchor {
            gap_days: Some(14),
            anchor_load_kg: None,
            anchor_e1rm_kg: None,
        });
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        assert_eq!(reduced.sets, 3);
        assert!(!reduced.bodyweight_set_loss);
        assert_eq!(reduced.effective_rir, Some(rir(3)));
        // A positive supplied (added) load scales instead of
        // losing the set: continuity enters the supplied ratio.
        cand.continuity = Some(crate::input::ContinuityAnchor {
            gap_days: Some(40),
            anchor_load_kg: None,
            anchor_e1rm_kg: None,
        });
        cand.load_fact.kind = crate::input::LoadFactKind::DoubleProgression;
        cand.load_fact.decision = Some(crate::input::ProgressionDecision::HoldLoad);
        cand.load_fact.base_load_kg = Some(10.0);
        cand.load_fact.prior_load_kg = Some(10.0);
        cand.load_fact.evidence_ref = Some("set:synthetic/1".to_string());
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        assert_eq!(reduced.sets, 3);
        assert!(!reduced.bodyweight_set_loss);
        assert!((reduced.load_reduction.supplied_load_ratio - 0.95).abs() < 1e-9);
        assert!((reduced.cumulative_factor - 0.95).abs() < 1e-9);
    }

    fn trim_item(
        slot_id: &str,
        exercise_id: &str,
        essential: bool,
        group: &str,
        sets: u32,
        spinal_cost: Option<f64>,
    ) -> TrimItem {
        TrimItem {
            slot_id: slot_id.to_string(),
            exercise_id: exercise_id.to_string(),
            essential,
            volume_target_key: Some(group.to_string()),
            sets,
            spinal_cost,
            reps_low: 5,
            effective_rir: Some(rir(2)),
            under_mev_touched: false,
        }
    }

    #[test]
    fn exposure_trim_budget_floor_and_under_mev_skip() {
        let mut doc = input();
        doc.trims.exposure.enabled = true;
        doc.trims.exposure.signal = ExposureSignal::High;
        doc.trims.exposure.ratio = Some(1.42);
        doc.trims.exposure.groups = vec![crate::input::ExposureGroupFact {
            group: "horizontal_pull".to_string(),
            acute_hard_sets: 12,
            chronic_hard_sets: 24,
            baseline: 6.0,
            ratio: Some(2.0),
            signal: ExposureSignal::High,
        }];
        let mut touched = trim_item("a", "row_a", false, "horizontal_pull", 3, Some(0.0));
        touched.under_mev_touched = true;
        let items = vec![
            touched,
            trim_item("b", "row_b", false, "horizontal_pull", 3, Some(0.0)),
            trim_item("c", "row_c", false, "horizontal_pull", 3, Some(0.0)),
        ];
        let result = apply_trims(&doc, &items);
        assert_eq!(result.sets, vec![3, 2, 3]);
        assert!(result.outcome.exposure.applied);
        assert_eq!(result.outcome.exposure.trimmed, vec!["row_b".to_string()]);
        assert_eq!(
            result.warnings[0].message,
            "MOD-EXP-001: exposure ratio 1.42 is high; trimmed row_b -1"
        );
    }

    #[test]
    fn mrv_trim_prior_plus_proposed_essential_preserved() {
        let mut doc = input();
        doc.trims.mrv.groups = vec![crate::input::MrvGroupFact {
            group: "squat".to_string(),
            mrv: 10,
            prior_sets: 8,
        }];
        let items = vec![
            trim_item("main", "squat_main", true, "squat", 3, Some(0.0)),
            trim_item("acc", "squat_acc", false, "squat", 3, Some(0.0)),
        ];
        let result = apply_trims(&doc, &items);
        // 8 + 6 = 14 > 10: accessory cut by 2 (never below 1).
        assert_eq!(result.sets, vec![3, 1]);
        assert!(result.outcome.mrv.applied);
        assert_eq!(result.outcome.mrv.reductions[0].sets_removed, 2);
        // Still over: over-MRV warning plus the trim warning.
        assert_eq!(result.outcome.mrv.warning_count, 2);
    }

    #[test]
    fn spinal_trim_removes_cheapest_and_names_essential_overage() {
        let mut doc = input();
        doc.trims.spinal.cap = 6.0;
        doc.trims.spinal.prior_cost = 4.0;
        let items = vec![
            trim_item("main", "squat_main", true, "squat", 3, Some(2.0)),
            trim_item("acc", "hinge_acc", false, "hinge", 3, Some(1.0)),
        ];
        let result = apply_trims(&doc, &items);
        // Scaled: prior 4 + main 2x0.85x0.85 + acc 1x0.85x0.85 > 6;
        // removing the accessory brings it under.
        assert!(result.outcome.spinal.applied);
        assert_eq!(result.outcome.spinal.removed, vec!["hinge_acc".to_string()]);
        assert_eq!(result.removed, vec![false, true]);
        // Essential-only overage: nothing removable, reason named.
        let items = vec![trim_item("main", "squat_main", true, "squat", 5, Some(3.0))];
        doc.trims.spinal.prior_cost = 5.0;
        let result = apply_trims(&doc, &items);
        assert!(!result.outcome.spinal.applied);
        assert_eq!(
            result.outcome.spinal.reason.as_deref(),
            Some("no_non_essential_spinal_work")
        );
    }

    #[test]
    fn spinal_week_judges_final_sets_and_composition() {
        // The emitted session's week fact (schema v27) reads the
        // final set counts, so a later fit cut lowers the cost the
        // host reports; prior exposures stay in the composition.
        let mut doc = input();
        doc.trims.spinal.cap = 6.0;
        doc.trims.spinal.prior_cost = 4.0;
        doc.trims.spinal.prior_mix = vec![crate::input::SpinalMixEntry {
            exercise_id: "squat_main".to_string(),
            exposures: 1,
        }];
        let item = |sets| SpinalWeekItem {
            exercise_id: "squat_main",
            sets,
            reps_low: 5,
            effective_rir: Some(rir(2)),
            spinal_cost: Some(2.0),
        };
        let full = spinal_week(&doc, &[item(5)]);
        let cut = spinal_week(&doc, &[item(3)]);
        assert_eq!(full.week, "2027-W01");
        assert_eq!(full.cap, 6.0);
        assert!(cut.cost < full.cost, "{} !< {}", cut.cost, full.cost);
        assert_eq!(cut.mix.len(), 1);
        assert_eq!(cut.mix[0].exercise_id, "squat_main");
        assert_eq!(cut.mix[0].exposures, 2);
    }
}

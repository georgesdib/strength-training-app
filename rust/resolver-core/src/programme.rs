//! Programme shaping owned by the core (issue #96): DUP (weekly
//! undulation) final-scheme resolution, the under-MEV accessory-set
//! obligation, and (schema v7, PR A) the injury-ceiling / per-lift /
//! deload load-reduction arithmetic.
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
//! group (template order) gains `add_sets` sets, capped at
//! `max_sets_per_item`, and those sets count in the volume ledger,
//! band gate, role-quality volume classes, injury load and time
//! estimate exactly like template sets. A group that cannot receive
//! its set is recorded with its reason (`injury`,
//! `no_eligible_accessory`, `max_sets_per_item`, `time_target`):
//! the obligation is documented when blocked, never silently
//! dropped and never allowed to make the session infeasible —
//! safety (injury) and the session time target outrank added
//! volume, as the Python safety/injury/time reducers did. There is
//! no Python under-MEV reducer in the flagged path any more, so
//! nothing can add the set twice.
//!
//! Neither DUP nor under-MEV warnings count in the quality key's
//! warning component: both are programme facts the athlete always
//! uses, not defects an assignment should be ranked down for
//! (a maximal-hinge warning must not steer selection away from the
//! hinge main lift the plan prescribes). Load-reduction warnings
//! likewise sit outside the key: the ceiling, per-lift step and
//! deload are applied to the winner only, never selection criteria.

use crate::input::{Candidate, LandmarkStatus, ResolverInput, SlotInput};
use crate::output::{
    DupApplied, UnderMevBlock, UnderMevInjuryBlock, UnderMevOutcome, UndulationOutcome, Warning,
};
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
/// messages are the Python path's exact strings (note parity):
/// maximal-hinge warnings first (template order), then the DUP week
/// line. `None` outcome when no session plan was supplied.
#[must_use]
pub fn undulation_outcome(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
) -> (Option<UndulationOutcome>, Vec<Warning>) {
    let Some(facts) = &input.undulation else {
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
/// Groups act in sorted order (Python parity); only the first
/// eligible non-essential item in a group is considered, exactly as
/// the Python reducer did (a first item at the ceiling blocks the
/// group rather than moving to the next item).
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
        let position = assignment.iter().position(|chosen| {
            !chosen.slot.essential
                && chosen.candidate.volume_target_key.as_deref() == Some(group.group.as_str())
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
            // Python note parity: injury_blocked is recorded only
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
        let current = chosen.slot.scheme.sets + plan.added[position];
        let add = cfg
            .add_sets
            .min(cfg.max_sets_per_item.saturating_sub(current));
        if add == 0 {
            plan.outcome.blocked.push(UnderMevBlock {
                group: group.group.clone(),
                reason: "max_sets_per_item".to_string(),
                region: None,
            });
            continue;
        }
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

/// Warnings for an under-MEV outcome, Python message parity:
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
    use crate::test_support::{candidate, input, slot};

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
            top_rir: Some(1),
            fallback_top_rir: Some(2),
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
        doc.under_mev.max_sets_per_item = 8;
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
        // lift is in group, so no eligible accessory (and, Python
        // parity, no injury_blocked row without an accessory).
        assert_eq!(plan.outcome.blocked.len(), 2);
        assert!(plan.outcome.injury_blocked.is_empty());
        let warnings = under_mev_warnings(&plan.outcome);
        assert_eq!(
            warnings[0].message,
            "MOD-VOL-002: under-MEV accessory progression: horizontal_pull:row+1"
        );
    }

    #[test]
    fn under_mev_injury_time_and_ceiling_blocks() {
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

        // Per-item ceiling: accessory already at max sets.
        let mut doc = input();
        doc.under_mev.enabled = true;
        doc.under_mev.max_sets_per_item = 3;
        doc.under_mev.groups = vec![under_group("horizontal_pull", None)];
        let plan = under_mev_plan(&doc, &assignment, 30.0);
        assert_eq!(plan.outcome.blocked[0].reason, "max_sets_per_item");

        // Disabled: no obligation, no outcome.
        let mut doc = input();
        doc.under_mev.groups = vec![under_group("horizontal_pull", None)];
        let plan = under_mev_plan(&doc, &assignment, 30.0);
        assert_eq!(plan.added, vec![0, 0]);
        assert!(!plan.outcome.applied);
    }

    #[test]
    fn undulation_outcome_warnings_parity() {
        let mut doc = input();
        doc.undulation = Some(UndulationFacts {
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
    pub effective_rir: Option<u32>,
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
}

fn round3(value: f64) -> f64 {
    // Format-then-parse so note rows round the way the Python note
    // rounds (half-even at three decimals), not half-away.
    format!("{value:.3}").parse().unwrap_or(value)
}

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
            weighted += weight * (value - 0.5);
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
        if (band - factor).abs() < 1e-9 {
            return match ladder.get(index + 1) {
                Some((lower, lower_rir)) => (*lower, rir_bump.max(*lower_rir)),
                None => (*band, rir_bump),
            };
        }
    }
    for (band, band_rir) in &ladder {
        if *band < factor - 1e-9 {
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
    let lift_stepped = lift_triggered && factor < band_factor - 1e-9;
    let reduced = factor < 1.0 - 1e-9 || rir_bump > 0;

    let mut rationale_refs: Vec<String> = Vec::new();
    if reduced {
        if facts.injury_ceiling < 1.0 {
            rationale_refs.push(format!("injury_ceiling:{:.2}", facts.injury_ceiling));
        }
        if lift_stepped {
            rationale_refs.push(format!("per_lift_adjustment:{lift_adj:+.3}"));
        }
    }

    // Base RIR: scheme plus flare/continuity only on the e1RM-solved
    // path (the path whose load those modifiers actually scaled);
    // adapter-supplied loads keep the scheme RIR as their base, as
    // the Python item did before its reducers ran.
    let core_solved = slot.scheme.load_source == crate::input::LoadSource::E1rm
        && candidate.e1rm_basis.is_some()
        && candidate.loadable
        && !candidate.time_based
        && !slot.scheme.power;
    let base_rir = if slot.scheme.power {
        None
    } else if core_solved {
        adjusted
            .as_ref()
            .and_then(|adj| crate::modifiers::effective_rir(slot.scheme.rir_low, adj))
            .or(slot.scheme.rir_low)
    } else {
        slot.scheme.rir_low
    };
    let bumped_rir = base_rir.map(|rir| (rir + rir_bump).min(settings.rir_cap));

    // Deload: scope + essential gate first; a local decision leaves
    // every item it does not name byte-identical.
    let deload_cfg = &input.deload.config;
    let decision = input.deload.applied.as_ref();
    let in_scope = decision.is_some_and(|d| {
        d.applies_to(&candidate.exercise_id) && (deload_cfg.include_essential || !slot.essential)
    });
    let pre_sets = slot.scheme.sets;
    let mut sets = pre_sets;
    let mut deload_ratio = 1.0;
    let mut deload_changed_sets = false;
    let mut deload_changed_load = false;
    let mut deload_rir_capped = false;
    let mut effective_rir = bumped_rir;
    if in_scope {
        // One-way floor: a 1-set item stays at 1 even when the
        // configured floor is 2; the reduction never raises sets.
        sets = pre_sets.min(
            deload_cfg
                .minimum_sets
                .max(pre_sets.saturating_sub(deload_cfg.set_reduction)),
        );
        deload_changed_sets = sets != pre_sets;
        // Most restrictive single factor: compare the deload
        // multiplier with the cumulative factor already applied to
        // this item's load. On the e1RM path that is adjusted/basis
        // (flare/continuity + injury factor); on the supplied-load
        // path only the injury factor scaled the load the adapter
        // will supply.
        let prior = if core_solved {
            match (&adjusted, &candidate.e1rm_basis) {
                (Some(adj), Some(basis)) if basis.kg > 0.0 => adj.e1rm_kg * factor / basis.kg,
                _ => factor,
            }
        } else {
            factor
        }
        .max(1e-9);
        if deload_cfg.load_multiplier < prior {
            deload_ratio = deload_cfg.load_multiplier / prior;
            deload_changed_load = candidate.loadable && !slot.scheme.power;
        }
        if let Some(rir) = effective_rir {
            let raised = rir + deload_cfg.rir_add;
            effective_rir = Some(if candidate.primary_compound {
                let capped = raised.min(deload_cfg.primary_rir_cap);
                deload_rir_capped = capped != raised;
                capped
            } else {
                raised
            });
        }
        rationale_refs.push("MOD-DELOAD-001".to_string());
    }

    // Combined ratio for an adapter-supplied load: the factor, the
    // Epley re-solve ratio for the RIR bump at final reps-low (the
    // load that keeps the same e1RM at the easier RIR), and the
    // deload ratio. Core-solved loads already include all three via
    // the scaled adjusted e1RM and final RIR.
    let resolve_ratio = match (base_rir, bumped_rir) {
        (Some(base), Some(bumped)) if rir_bump > 0 && bumped > base => {
            (1.0 + f64::from(slot.scheme.reps_low + base) / 30.0)
                / (1.0 + f64::from(slot.scheme.reps_low + bumped) / 30.0)
        }
        _ => 1.0,
    };
    let supplied_load_ratio = factor * resolve_ratio * deload_ratio;

    let adjusted = adjusted.map(|mut adj| {
        adj.e1rm_kg *= factor * deload_ratio;
        adj.factor *= factor * deload_ratio;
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
    }
}

/// Warning for the injury/per-lift stage, message-identical to the
/// Python reducer's. `None` when nothing was reduced.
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

/// Deload outcome + warning for the winning assignment, or
/// `(None, None)` when no decision was applied. Warning copy is the
/// Python reducer's exact wording per scope: the warning is the
/// whole safety story for an automatic scoped change.
#[must_use]
pub fn deload_outcome(
    input: &ResolverInput,
    reduced: &[ReducedSlot],
) -> (Option<crate::output::DeloadOutcome>, Option<Warning>) {
    let Some(decision) = &input.deload.applied else {
        return (None, None);
    };
    let cfg = &input.deload.config;
    let label = if decision.trigger.contains("reactive") {
        "reactive deload: "
    } else {
        ""
    };
    let message = match decision.scope.as_str() {
        "local" => {
            let (scope_label, unchanged) = match decision.scope_source.as_str() {
                "attributed" => (
                    format!("{} attributed exercise(s)", decision.exercise_ids.len()),
                    "items outside the scope unchanged",
                ),
                "mixed" => (
                    format!("{} exercises", decision.exercise_ids.len()),
                    "attribution used where recorded; items outside the scope unchanged",
                ),
                _ => (
                    format!("{} mapped exercises", decision.exercise_ids.len()),
                    "unrelated patterns unchanged",
                ),
            };
            format!(
                "MOD-DELOAD-001: {}; in scope: {scope_label} ({}); \
                 sets -{} (floor {}), load factor {:.0}% (most restrictive), \
                 RIR +{}; {unchanged}. Clears with a level 0 reading.",
                decision.reason,
                decision.regions.join(", "),
                cfg.set_reduction,
                cfg.minimum_sets,
                cfg.load_multiplier * 100.0,
                cfg.rir_add,
            )
        }
        "spinal_cost" => format!(
            "MOD-DELOAD-001: {label}{}; sets -{} (floor {}), \
             load factor {:.0}% (most restrictive), RIR +{}; in scope: {} \
             high-fatigue spinal exercise(s); unrelated work unchanged. \
             Clears when the weekly spinal cost returns under the cap.",
            decision.reason,
            cfg.set_reduction,
            cfg.minimum_sets,
            cfg.load_multiplier * 100.0,
            cfg.rir_add,
            decision.exercise_ids.len(),
        ),
        _ => format!(
            "MOD-DELOAD-001: {label}{}; sets -{} (floor {}), \
             load factor {:.0}% (most restrictive), RIR +{}",
            decision.reason,
            cfg.set_reduction,
            cfg.minimum_sets,
            cfg.load_multiplier * 100.0,
            cfg.rir_add,
        ),
    };
    let outcome = crate::output::DeloadOutcome {
        trigger: decision.trigger.clone(),
        reason: decision.reason.clone(),
        block_week: decision.block_week,
        scope: decision.scope.clone(),
        scope_source: decision.scope_source.clone(),
        attribution: decision.attribution.clone(),
        regions: decision.regions.clone(),
        patterns: decision.patterns.clone(),
        evidence: decision.evidence.clone(),
        policy: decision.policy.clone(),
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
    };
    (
        Some(outcome),
        Some(Warning {
            code: "deload_applied".to_string(),
            message,
            slot_id: None,
        }),
    )
}

/// Suggestion-only outcome + warning. No arithmetic: train as
/// planned unless confirmed.
#[must_use]
pub fn deload_suggestion_outcome(
    input: &ResolverInput,
) -> (
    Option<crate::output::DeloadSuggestionOutcome>,
    Option<Warning>,
) {
    let Some(suggestion) = &input.deload.suggestion else {
        return (None, None);
    };
    (
        Some(crate::output::DeloadSuggestionOutcome {
            trigger: suggestion.trigger.clone(),
            reason: suggestion.reason.clone(),
            block_week: suggestion.block_week,
            applied: false,
        }),
        Some(Warning {
            code: "deload_suggestion".to_string(),
            message: format!(
                "deload suggested: {}; train as planned unless confirmed",
                suggestion.reason
            ),
            slot_id: None,
        }),
    )
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod reduction_tests {
    use super::*;
    use crate::input::{DeloadDecisionFact, DeloadSuggestionFact, E1rmBasis, Role};
    use crate::test_support::{candidate, input, slot};
    use std::collections::BTreeMap;

    fn decision(scope: &str, ids: Vec<&str>) -> DeloadDecisionFact {
        DeloadDecisionFact {
            trigger: "scheduled".to_string(),
            reason: "scheduled deload".to_string(),
            block_week: Some(5),
            scope: scope.to_string(),
            scope_source: "mapped".to_string(),
            attribution: Vec::new(),
            regions: vec!["shoulder".to_string()],
            patterns: Vec::new(),
            evidence: Vec::new(),
            policy: "MOD-DELOAD-001".to_string(),
            exercise_ids: ids.iter().map(|id| (*id).to_string()).collect(),
        }
    }

    fn basis(cand: &mut Candidate, kg: f64) {
        cand.e1rm_basis = Some(E1rmBasis {
            kg,
            quality: "ok".to_string(),
            age_days: Some(1),
            selector: "median".to_string(),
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
        assert_eq!(reduced.effective_rir, Some(3)); // scheme 2 + bump 1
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
        assert_eq!(reduced.effective_rir, Some(4)); // 2 + 2, at cap
    }

    #[test]
    fn deload_full_scope_most_restrictive_and_floor() {
        let mut doc = input();
        doc.deload.applied = Some(decision("full", vec![]));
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
        assert_eq!(reduced.effective_rir, Some(3));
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
        assert_eq!(reduced.effective_rir, Some(4));
        assert!(reduced.deload_rir_capped);
    }

    #[test]
    fn deload_local_scope_and_essential_gate_leave_others_identical() {
        let mut doc = input();
        doc.deload.applied = Some(decision("local", vec!["bench"]));
        let acc = slot("acc", Role::Accessory, false, vec![]);
        let cand = candidate("row", "horizontal_pull");
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        assert_eq!(reduced.sets, 3);
        assert_eq!(reduced.effective_rir, Some(2));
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
        doc.deload.suggestion = Some(DeloadSuggestionFact {
            trigger: "scheduled".to_string(),
            reason: "scheduled deload week 5".to_string(),
            block_week: Some(5),
        });
        let main = slot("main", Role::Main, true, vec![]);
        let cand = candidate("squat", "squat");
        let reduced = reduce_slot(&doc, &main, &cand, None);
        assert_eq!(reduced.sets, 3);
        assert_eq!(reduced.effective_rir, Some(2));
        let (outcome, warning) = deload_suggestion_outcome(&doc);
        assert!(!outcome.unwrap().applied);
        assert_eq!(
            warning.unwrap().message,
            "deload suggested: scheduled deload week 5; train as planned unless confirmed"
        );
        let (outcome, warning) = deload_outcome(&doc, &[reduced]);
        assert!(outcome.is_none() && warning.is_none());
    }

    #[test]
    fn supplied_load_ratio_carries_factor_resolve_and_deload() {
        let mut doc = input();
        doc.deload.applied = Some(decision("full", vec![]));
        let acc = slot("acc", Role::Accessory, false, vec![]);
        let mut cand = candidate("curl", "elbow_flexion");
        cand.load_adjustment.injury_ceiling = 0.60; // factor 0.95, bump 1
        let reduced = reduce_slot(&doc, &acc, &cand, None);
        // prior 0.95 > 0.90, so deload ratio = 0.90/0.95; supplied
        // ratio = 0.95 * epley(5 reps, RIR 2->3) * 0.90/0.95.
        let expected = 0.90 * (1.0 + 7.0 / 30.0) / (1.0 + 8.0 / 30.0);
        assert!((reduced.load_reduction.supplied_load_ratio - expected).abs() < 1e-9);
        assert_eq!(reduced.effective_rir, Some(4)); // 2 + 1 bump + 1 deload
    }
}

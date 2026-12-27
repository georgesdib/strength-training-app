//! Programme shaping owned by the core (schema v6, issue #96):
//! DUP (weekly undulation) final-scheme resolution and the under-MEV
//! accessory-set obligation.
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
//! hinge main lift the plan prescribes).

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

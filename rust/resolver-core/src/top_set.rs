//! Top-set + back-offs structure (P2).
//!
//! Eligibility: main role, at least two sets, usable adjusted load, no
//! blocker (applied deload/competition taper/flare). Since schema v7
//! (issue #96 PR A) the deload blocker is derived from the decision
//! fact and the injury/per-lift RIR bump shapes the groups: a bump up
//! to the supplied `max_absorbed_rir_bump` (DEC-RESOLVER-14 policy
//! from YAML, never compiled in) raises the top-set RIR (capped at
//! the fallback ceiling) and the back-offs take the raised effective
//! RIR; a larger bump withholds structure
//! (`adjustment_rir_bump_{n}`) because the effort target has moved
//! too far for a top set to mean anything.
//! Unexpected blockers are `fallback` under preferred intent and
//! `unsatisfied` under required. The injury-preference safety
//! override is applied by `resolve` after the final session fit,
//! because it needs the final prescribed sets: an active injury load
//! plus an outside-policy top set on an ineligible primary lift
//! becomes `fallback`/`safety_override` under either intent
//! (`RESOLVER-ALGORITHM.md` §8.2, `DEC-RESOLVER-40`). Other blockers
//! keep their existing statuses.
//! Groups are ordered top set then back-offs; this is set configuration,
//! not extra volume.

use crate::input::{
    Candidate, FlareSeverity, LoadFactKind, ModifierInputs, Role, SlotInput, TopSetConstraint,
    TopSetIntent,
};
use crate::loads::{epley_load, round_down, UNKNOWN_INCREMENT_KG};
use crate::modifiers::Adjusted;
use crate::output::{SetGroup, TopSetBlock, TopSetStatus};
use crate::rir::WorkingRir;

fn block(status: TopSetStatus, reason: &str) -> TopSetBlock {
    TopSetBlock {
        status,
        reason: Some(reason.to_string()),
        top_set: None,
        back_offs: Vec::new(),
    }
}

fn blocked_status(intent: TopSetIntent) -> TopSetStatus {
    match intent {
        TopSetIntent::Required => TopSetStatus::Unsatisfied,
        _ => TopSetStatus::Fallback,
    }
}

/// Facts of the reduced forced pick that a kept group shape is solved from.
pub struct ShapeLoad<'a> {
    /// Modified e1RM, when the load is core-solved.
    pub adjusted: Option<&'a Adjusted>,
    /// The slot's final RIR, after every modifier.
    pub effective_rir: Option<WorkingRir>,
    /// Ratio applied to a supplied base load.
    pub supplied_ratio: f64,
    /// Back-flare effort floor, when this exercise is held.
    pub hold_floor: Option<WorkingRir>,
    /// Erector-dose ceiling load, which replaces every group load.
    pub dose_load_kg: Option<f64>,
    /// Final prescribed sets.
    pub sets: u32,
}

/// Solve a load for each group of a kept shape (a swap of a structured
/// item). Each group is solved like the slot itself, at its own reps and
/// at its RIR plus whatever the modifiers added to the slot's. `None`
/// (straight sets) when the set count changed or a load is unknown.
#[must_use]
pub fn shaped(
    slot: &SlotInput,
    candidate: &Candidate,
    facts: &ShapeLoad<'_>,
) -> Option<TopSetBlock> {
    if slot.scheme.power || slot.group_shape.iter().map(|g| g.sets).sum::<u32>() != facts.sets {
        return None;
    }
    let added = match (facts.effective_rir, slot.scheme.rir_low) {
        (Some(effective), Some(base)) => effective.get().saturating_sub(base.get()),
        _ => 0,
    };
    let mut groups = Vec::with_capacity(slot.group_shape.len());
    for shape in &slot.group_shape {
        let rir = shape.rir.map(|rir| {
            let raised = rir.saturating_add(added);
            facts.hold_floor.map_or(raised, |floor| raised.max(floor))
        });
        let mut at_group = slot.clone();
        at_group.scheme.reps_low = shape.reps_low;
        let load_kg = facts.dose_load_kg.or_else(|| {
            crate::loads::solve(
                &at_group,
                candidate,
                facts.adjusted.cloned(),
                rir,
                facts.supplied_ratio,
            )
            .load_kg
        })?;
        groups.push(SetGroup {
            sets: shape.sets,
            reps_low: shape.reps_low,
            reps_high: shape.reps_high,
            rir,
            load_kg: Some(load_kg),
        });
    }
    let mut groups = groups.into_iter();
    Some(TopSetBlock {
        status: TopSetStatus::Applied,
        reason: None,
        top_set: groups.next(),
        back_offs: groups.collect(),
    })
}

/// Decide top-set structure for the winning slot. `None` for non-main
/// slots (structure only applies to the main lift). `slot` carries
/// final sets/reps; `adjusted` is post-reduction; `rir_bump` and
/// `effective_rir` come from `programme::reduce_slot`;
/// `deload_applied` is the decision-fact blocker (any applied scope
/// blocks, per RESOLVER-ALGORITHM.md) and `hold_raised` the
/// back-flare effort hold actually raising the main RIR (schema
/// v8): a safety hold keeps straight sets rather than flattening
/// into a near-normal top set, per RESOLVER-ALGORITHM.md.
#[must_use]
#[allow(clippy::too_many_arguments, clippy::too_many_lines)]
pub fn decide(
    slot: &SlotInput,
    candidate: &Candidate,
    constraint: &TopSetConstraint,
    modifiers: &ModifierInputs,
    adjusted: Option<&Adjusted>,
    deload_applied: bool,
    hold_raised: bool,
    rir_bump: u32,
    effective_rir: Option<WorkingRir>,
) -> Option<TopSetBlock> {
    if slot.role != Role::Main {
        return None;
    }
    if constraint.intent == TopSetIntent::Off {
        return Some(block(TopSetStatus::NotApplicable, "intent_off"));
    }
    let b = &constraint.blockers;
    // Blockers before the set-count check: a deload that also cut
    // the main lift to one set reports the deload, not the count.
    let blocker = if deload_applied {
        Some("deload")
    } else if b.taper {
        Some("taper")
    } else if modifiers
        .flare
        .is_some_and(|reading| reading.severity == FlareSeverity::Full)
    {
        Some("flare")
    } else if hold_raised {
        Some("back_flare_hold")
    } else {
        None
    };
    if let Some(reason) = blocker {
        return Some(block(blocked_status(constraint.intent), reason));
    }
    if slot.scheme.sets < 2 {
        return Some(block(TopSetStatus::NotApplicable, "fewer_than_two_sets"));
    }
    // The supplied `top_set_would_apply` fact is the eligibility
    // authority (eligible lift, session-main rule, essential RIR
    // scheme, >=2 sets, usable basis) — the same fact the evaluator
    // gate reads, so output and quality key cannot disagree. A
    // supplied false withholds structure even for a taxonomy main
    // lift; a supplied true applies even if `main_lift` is false.
    // `None` (unknown) is neutral: fall back to the taxonomy flag.
    // A supplied load shape (bodyweight/power/progression/time/
    // latest-load) has no e1RM top set to structure, whatever the
    // supplied fact says.
    let outside_policy = candidate.load_fact.kind != LoadFactKind::E1rm
        || match candidate.top_set_would_apply {
            Some(applies) => !applies,
            None => !candidate.main_lift,
        };
    if outside_policy {
        return Some(block(blocked_status(constraint.intent), "outside_policy"));
    }
    let Some(adj) = adjusted else {
        return Some(block(blocked_status(constraint.intent), "no_usable_load"));
    };
    // Top RIR: the final DUP scheme's resolved value when DUP
    // applies (issue #96: the top set sees the final scheme,
    // fallback included), else the session resolved value
    // (competition peak resolves to 1 in the exporter), capped at
    // the fallback ceiling. A supplied `None` means the configured
    // RIR sits above the ceiling: structure withholds as outside
    // policy (RESOLVER-ALGORITHM.md). No readiness raise: readiness is retired
    // (DEC-READINESS-25).
    let resolved_top_rir = match crate::programme::final_scheme(slot, candidate) {
        Some((_, _, _, fallback_used)) => match slot.dup.as_ref() {
            Some(dup) if fallback_used => dup.fallback_top_rir,
            Some(dup) => dup.top_rir,
            None => constraint.top_rir,
        },
        None => constraint.top_rir,
    };
    let Some(resolved_top_rir) = resolved_top_rir else {
        return Some(block(blocked_status(constraint.intent), "outside_policy"));
    };
    if rir_bump > constraint.max_absorbed_rir_bump {
        let reason = format!("adjustment_rir_bump_{rir_bump}");
        return Some(block(blocked_status(constraint.intent), &reason));
    }
    // An absorbed bump raises the top RIR by the bump (still capped
    // at the fallback ceiling); back-offs take the raised effective RIR.
    let top_rir = resolved_top_rir
        .saturating_add(rir_bump)
        .min(constraint.fallback_above_rir);
    let inc = candidate.load_increment_kg.filter(|i| *i > 0.0);
    let inc = inc.unwrap_or(UNKNOWN_INCREMENT_KG);
    let top_load = round_down(epley_load(adj.e1rm_kg, slot.scheme.reps_low, top_rir), inc);
    let backoff_load = round_down(top_load * constraint.backoff_percent, inc);
    Some(TopSetBlock {
        status: TopSetStatus::Applied,
        reason: None,
        top_set: Some(SetGroup {
            sets: 1,
            reps_low: slot.scheme.reps_low,
            reps_high: slot.scheme.reps_high,
            rir: Some(top_rir),
            load_kg: Some(top_load),
        }),
        back_offs: vec![SetGroup {
            sets: slot.scheme.sets - 1,
            reps_low: slot.scheme.reps_low,
            reps_high: slot.scheme.reps_high,
            rir: if rir_bump > 0 {
                effective_rir.or(slot.scheme.rir_low)
            } else {
                slot.scheme.rir_low
            },
            load_kg: Some(backoff_load),
        }],
    })
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::E1rmBasis;
    use crate::modifiers;
    use crate::test_support::{candidate, input, rir, slot};

    fn setup(intent: TopSetIntent) -> (crate::ResolverInput, SlotInput, Candidate) {
        let mut doc = input();
        doc.constraints.top_set.intent = intent;
        let s = slot("main", Role::Main, true, vec![candidate("a", "squat")]);
        let mut c = candidate("a", "squat");
        c.main_lift = true;
        c.load_fact.kind = crate::input::LoadFactKind::E1rm;
        c.load_fact.unknown_reason = None;
        c.e1rm_basis = Some(E1rmBasis {
            kg: 200.0,
            quality: crate::input::E1rmQuality::Ok,
            age_days: None,
            selector: crate::input::E1rmSelector::Median,
            reference: "set:s1/1".to_string(),
            source_sets: Some(1),
            decay_factor: 1.0,
            above_typical: None,
        });
        (doc, s, c)
    }

    #[test]
    fn applied_top_and_backoffs() {
        let (doc, s, c) = setup(TopSetIntent::Preferred);
        let adj = modifiers::adjust(200.0, &s, &c, &doc.modifiers, &doc.settings.modifiers);
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            Some(&adj),
            false,
            false,
            0,
            Some(rir(2)),
        )
        .unwrap();
        assert_eq!(out.status, TopSetStatus::Applied);
        assert_eq!(out.top_set.unwrap().load_kg, Some(165.0));
        assert_eq!(out.back_offs[0].sets, 2);
        assert_eq!(out.back_offs[0].load_kg, Some(140.0));
    }

    #[test]
    fn blocker_fallback_vs_unsatisfied() {
        let (mut doc, s, c) = setup(TopSetIntent::Preferred);
        let adj = modifiers::adjust(200.0, &s, &c, &doc.modifiers, &doc.settings.modifiers);
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            Some(&adj),
            true,
            false,
            0,
            Some(rir(2)),
        )
        .unwrap();
        assert_eq!(
            (out.status, out.reason.as_deref()),
            (TopSetStatus::Fallback, Some("deload"))
        );
        doc.constraints.top_set.intent = TopSetIntent::Required;
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            Some(&adj),
            true,
            false,
            0,
            Some(rir(2)),
        )
        .unwrap();
        assert_eq!(out.status, TopSetStatus::Unsatisfied);
    }

    #[test]
    fn supplied_would_apply_fact_is_the_eligibility_authority() {
        // Regression (#88): decide used `main_lift` while the
        // evaluator gate used `top_set_would_apply`, so output could
        // say applied while the quality key said required-unsatisfied.
        let (mut doc, s, mut c) = setup(TopSetIntent::Preferred);
        c.main_lift = true;
        c.top_set_would_apply = Some(false);
        let adj = modifiers::adjust(200.0, &s, &c, &doc.modifiers, &doc.settings.modifiers);
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            Some(&adj),
            false,
            false,
            0,
            Some(rir(2)),
        )
        .unwrap();
        assert_eq!(
            (out.status, out.reason.as_deref()),
            (TopSetStatus::Fallback, Some("outside_policy"))
        );
        doc.constraints.top_set.intent = TopSetIntent::Required;
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            Some(&adj),
            false,
            false,
            0,
            Some(rir(2)),
        )
        .unwrap();
        assert_eq!(out.status, TopSetStatus::Unsatisfied);
        // Supplied true wins over a false taxonomy flag.
        doc.constraints.top_set.intent = TopSetIntent::Preferred;
        c.main_lift = false;
        c.top_set_would_apply = Some(true);
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            Some(&adj),
            false,
            false,
            0,
            Some(rir(2)),
        )
        .unwrap();
        assert_eq!(out.status, TopSetStatus::Applied);
        // Unknown fact is neutral: taxonomy flag decides.
        c.top_set_would_apply = None;
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            Some(&adj),
            false,
            false,
            0,
            Some(rir(2)),
        )
        .unwrap();
        assert_eq!(
            (out.status, out.reason.as_deref()),
            (TopSetStatus::Fallback, Some("outside_policy"))
        );
        c.main_lift = true;
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            Some(&adj),
            false,
            false,
            0,
            Some(rir(2)),
        )
        .unwrap();
        assert_eq!(out.status, TopSetStatus::Applied);
    }

    #[test]
    fn taper_blocker_withholds_structure_without_load_multiplier() {
        // Competition taper (issue #88) only blocks the
        // top set; there is no core taper load multiplier to apply.
        let (mut doc, s, c) = setup(TopSetIntent::Preferred);
        doc.constraints.top_set.blockers.taper = true;
        let adj = modifiers::adjust(200.0, &s, &c, &doc.modifiers, &doc.settings.modifiers);
        assert_eq!(adj.e1rm_kg, 200.0);
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            Some(&adj),
            false,
            false,
            0,
            Some(rir(2)),
        )
        .unwrap();
        assert_eq!(
            (out.status, out.reason.as_deref()),
            (TopSetStatus::Fallback, Some("taper"))
        );
    }

    #[test]
    fn off_and_non_main() {
        let (doc, s, c) = setup(TopSetIntent::Off);
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            None,
            false,
            false,
            0,
            None,
        )
        .unwrap();
        assert_eq!(out.status, TopSetStatus::NotApplicable);
        let acc = slot("acc", Role::Accessory, false, vec![candidate("x", "core")]);
        assert!(decide(
            &acc,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            None,
            false,
            false,
            0,
            None
        )
        .is_none());
    }

    #[test]
    fn supplied_absorbed_bump_limit_governs() {
        // DEC-RESOLVER-14 limit is supplied policy: with the YAML
        // value 1 a bump of 2 withholds structure; supplying 2
        // absorbs it. No compiled limit decides either outcome.
        let (mut doc, s, c) = setup(TopSetIntent::Preferred);
        let adj = modifiers::adjust(200.0, &s, &c, &doc.modifiers, &doc.settings.modifiers);
        let decide_bump2 = |doc: &crate::ResolverInput| {
            decide(
                &s,
                &c,
                &doc.constraints.top_set,
                &doc.modifiers,
                Some(&adj),
                false,
                false,
                2,
                Some(rir(4)),
            )
            .unwrap()
        };
        assert_eq!(doc.constraints.top_set.max_absorbed_rir_bump, 1);
        let out = decide_bump2(&doc);
        assert_eq!(
            (out.status, out.reason.as_deref()),
            (TopSetStatus::Fallback, Some("adjustment_rir_bump_2"))
        );
        doc.constraints.top_set.max_absorbed_rir_bump = 2;
        let out = decide_bump2(&doc);
        assert_eq!(out.status, TopSetStatus::Applied);
        // Top RIR raised by the absorbed bump, capped at the ceiling.
        assert_eq!(out.top_set.unwrap().rir, Some(rir(2)));
        doc.constraints.top_set.max_absorbed_rir_bump = 0;
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            Some(&adj),
            false,
            false,
            1,
            Some(rir(3)),
        )
        .unwrap();
        assert_eq!(
            (out.status, out.reason.as_deref()),
            (TopSetStatus::Fallback, Some("adjustment_rir_bump_1"))
        );
    }

    #[test]
    fn back_flare_hold_raised_blocks_structure() {
        let (doc, s, c) = setup(TopSetIntent::Preferred);
        let adj = modifiers::adjust(200.0, &s, &c, &doc.modifiers, &doc.settings.modifiers);
        let out = decide(
            &s,
            &c,
            &doc.constraints.top_set,
            &doc.modifiers,
            Some(&adj),
            false,
            true,
            0,
            Some(rir(3)),
        )
        .unwrap();
        assert_eq!(
            (out.status, out.reason.as_deref()),
            (TopSetStatus::Fallback, Some("back_flare_hold"))
        );
    }
}

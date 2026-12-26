//! Resolution pipeline: eligibility → dwell → search → evaluator.
//!
//! [`resolve_document`] is the whole P1 selection core. It either
//! returns a valid assignment with first-class diagnostics, or a
//! typed infeasibility naming the hard constraint and slot — the
//! caller decides the fallback; the algorithm never quietly
//! improvises. Infeasibility is reserved for essential structure: an
//! essential slot (or choose-one group with an essential alternative)
//! with no eligible candidate, a required pattern that cannot be
//! covered, the spinal cap, or a node budget that bound before any
//! complete assignment was reached. A non-essential slot/group with
//! an empty eligible pool is skipped with a warning instead.
//!
//! Loads are stubbed until P2, clearly: every assignment carries a
//! null load with reason `loads_stubbed_p2`, no warm-ups and no
//! top-set block, and a `loads_stubbed_p2` warning is emitted. The
//! volume ledger and time estimate are computed from scheme facts
//! (the band gate and time-over components need them in P1); they do
//! not model indirect/effective sets or load-dependent structure.

use crate::dwell;
use crate::eligibility;
use crate::evaluator;
use crate::input::{ResolverInput, SUPPORTED_SCHEMA_VERSION};
use crate::output::{
    BandPosition, Diagnostics, DwellOrdering, Exclusion, Infeasibility, InfeasibleConstraint,
    ResolverOutput, SearchStats, SlotAssignment, VolumeLedgerEntry, Warning,
};
use crate::role_quality::Chosen;
use crate::search;
use crate::ResolveError;

fn invalid(message: String) -> ResolveError {
    ResolveError::InvalidInput { message }
}

fn check_finite(name: &str, value: f64) -> Result<(), ResolveError> {
    if value.is_finite() {
        Ok(())
    } else {
        Err(invalid(format!("{name} must be finite, got {value}")))
    }
}

/// Structural validation beyond serde decoding: duplicate ids,
/// dangling choose-one references and out-of-range facts are invalid
/// input, not infeasibility — the document itself is malformed.
fn validate_slots(input: &ResolverInput) -> Result<Vec<&str>, ResolveError> {
    let mut slot_ids: Vec<&str> = Vec::new();
    for slot in &input.slots {
        if slot.id.is_empty() || slot_ids.contains(&slot.id.as_str()) {
            return Err(invalid(format!("duplicate or empty slot id {:?}", slot.id)));
        }
        slot_ids.push(&slot.id);
        if slot.scheme.sets == 0 {
            return Err(invalid(format!("slot {} has zero sets", slot.id)));
        }
        if slot.scheme.reps_low > slot.scheme.reps_high {
            return Err(invalid(format!(
                "slot {} reps_low exceeds reps_high",
                slot.id
            )));
        }
        if let (Some(low), Some(high)) = (slot.scheme.rir_low, slot.scheme.rir_high) {
            if low > high {
                return Err(invalid(format!(
                    "slot {} rir_low exceeds rir_high",
                    slot.id
                )));
            }
        }
        let mut candidate_ids: Vec<&str> = Vec::new();
        for candidate in &slot.candidates {
            if candidate.exercise_id.is_empty()
                || candidate_ids.contains(&candidate.exercise_id.as_str())
            {
                return Err(invalid(format!(
                    "duplicate or empty candidate id {:?} in slot {}",
                    candidate.exercise_id, slot.id
                )));
            }
            candidate_ids.push(&candidate.exercise_id);
            if let Some(cost) = candidate.spinal_cost {
                check_finite("spinal_cost", cost)?;
                if cost < 0.0 {
                    return Err(invalid(format!(
                        "spinal_cost of {} is negative",
                        candidate.exercise_id
                    )));
                }
            }
            if let Some(stimulus) = candidate.stimulus_rating {
                if !(1..=3).contains(&stimulus) {
                    return Err(invalid(format!(
                        "stimulus_rating of {} must be 1..=3",
                        candidate.exercise_id
                    )));
                }
            }
            if let Some(tax) = candidate.selection_tax {
                for (axis, value) in [
                    ("axial", tax.axial),
                    ("systemic", tax.systemic),
                    ("skill", tax.skill),
                    ("rom", tax.rom),
                ] {
                    if !(1..=3).contains(&value) {
                        return Err(invalid(format!(
                            "selection_tax.{axis} of {} must be 1..=3",
                            candidate.exercise_id
                        )));
                    }
                }
            }
            if let Some(exposure) = &candidate.exposure {
                if let Some(intensity) = exposure.intensity {
                    check_finite("exposure.intensity", intensity)?;
                }
            }
        }
    }
    Ok(slot_ids)
}

fn validate_groups(input: &ResolverInput, slot_ids: &[&str]) -> Result<(), ResolveError> {
    let mut grouped: Vec<&str> = Vec::new();
    let mut group_ids: Vec<&str> = Vec::new();
    for group in &input.choose_one_groups {
        if group.id.is_empty() || group_ids.contains(&group.id.as_str()) {
            return Err(invalid(format!(
                "duplicate or empty choose-one group id {:?}",
                group.id
            )));
        }
        group_ids.push(&group.id);
        if group.slot_ids.is_empty() {
            return Err(invalid(format!(
                "choose-one group {} has no alternatives",
                group.id
            )));
        }
        for slot_id in &group.slot_ids {
            if !slot_ids.contains(&slot_id.as_str()) {
                return Err(invalid(format!(
                    "choose-one group {} references unknown slot {slot_id}",
                    group.id
                )));
            }
            if grouped.contains(&slot_id.as_str()) {
                return Err(invalid(format!(
                    "slot {slot_id} belongs to more than one choose-one group"
                )));
            }
            grouped.push(slot_id);
        }
    }
    Ok(())
}

fn validate_constraints(input: &ResolverInput) -> Result<(), ResolveError> {
    let spinal = &input.constraints.spinal;
    check_finite("spinal.cap", spinal.cap)?;
    check_finite("spinal.spent", spinal.spent)?;
    if spinal.cap < 0.0 || spinal.spent < 0.0 {
        return Err(invalid("spinal cap/spent must not be negative".to_string()));
    }
    let volume = &input.constraints.volume;
    let mut groups: Vec<&str> = Vec::new();
    for group in &volume.groups {
        if groups.contains(&group.group.as_str()) {
            return Err(invalid(format!("duplicate volume group {}", group.group)));
        }
        groups.push(&group.group);
        check_finite("volume.target_sets", group.target_sets)?;
        check_finite("volume.done_sets", group.done_sets)?;
        if group.target_sets < 0.0 || group.done_sets < 0.0 {
            return Err(invalid(format!(
                "volume group {} has negative target/done",
                group.group
            )));
        }
    }
    check_finite("volume.band_low_total_sets", volume.band_low_total_sets)?;
    check_finite("volume.band_high_total_sets", volume.band_high_total_sets)?;
    check_finite("volume.tolerance", volume.tolerance)?;
    check_finite("volume.band_min_sets", volume.band_min_sets)?;
    if volume.band_low_total_sets > volume.band_high_total_sets
        || volume.tolerance < 0.0
        || volume.band_min_sets < 0.0
    {
        return Err(invalid("volume band/tolerance is malformed".to_string()));
    }
    check_finite("dwell.tau", input.settings.dwell.tau)?;
    check_finite("dwell.probability", input.settings.dwell.probability)?;
    if !(0.0..=1.0).contains(&input.settings.dwell.probability) {
        return Err(invalid(
            "dwell.probability must be within 0..=1".to_string(),
        ));
    }
    for (region, weights) in &input.settings.injury_preference.region_weights {
        for (dimension, weight) in weights {
            check_finite("injury region weight", *weight)?;
            if *weight < 0.0 {
                return Err(invalid(format!(
                    "injury weight {region}/{dimension} is negative"
                )));
            }
        }
    }
    for value in input.settings.injury_preference.level_values.values() {
        check_finite("injury level value", *value)?;
    }
    check_finite("time.set_seconds", input.settings.time.set_seconds)?;
    check_finite(
        "time.warmup_estimate_minutes",
        input.settings.time.warmup_estimate_minutes,
    )?;
    Ok(())
}

fn validate(input: &ResolverInput) -> Result<(), ResolveError> {
    let slot_ids = validate_slots(input)?;
    validate_groups(input, &slot_ids)?;
    validate_constraints(input)
}

/// Eligibility then dwell per slot, template order. Exclusions merge
/// in catalogue order within each slot. Returns dwell-ordered pools,
/// exclusions, dwell diagnostics and global warnings so far.
fn eligibility_and_dwell(
    input: &ResolverInput,
) -> (
    Vec<Vec<usize>>,
    Vec<Exclusion>,
    Vec<DwellOrdering>,
    Vec<Warning>,
) {
    // Eligibility, then dwell, per slot in template order. Exclusions
    // merge in catalogue order within each slot.
    let base_seed = input.settings.dwell.seed.unwrap_or_else(dwell::free_seed);
    let mut ordered: Vec<Vec<usize>> = Vec::with_capacity(input.slots.len());
    let mut exclusions: Vec<Exclusion> = Vec::new();
    let mut dwell_ordering = Vec::with_capacity(input.slots.len());
    let mut warnings: Vec<Warning> = Vec::new();
    for slot in &input.slots {
        let eligible = eligibility::eligible_candidates(slot, input.settings.eligibility);
        let dwell = dwell::order_slot(slot, &eligible.eligible, &input.settings.dwell, base_seed);
        let mut slot_exclusions = eligible.exclusions;
        slot_exclusions.extend(dwell.exclusions);
        slot_exclusions.sort_by_key(|exclusion| {
            slot.candidates
                .iter()
                .position(|candidate| candidate.exercise_id == exclusion.exercise_id)
                .unwrap_or(usize::MAX)
        });
        exclusions.extend(slot_exclusions);
        if let Some(warning) = dwell.warning {
            warnings.push(warning);
        }
        dwell_ordering.push(dwell.ordering);
        ordered.push(dwell.ordered);
    }

    (ordered, exclusions, dwell_ordering, warnings)
}

/// Apply the empty-pool rules: essential empty units are typed
/// infeasibility (returned as `Err` output, not an error); non-essential
/// empty units are skipped with a warning. Searchable units remain.
fn searchable_units(
    input: &ResolverInput,
    units: &[search::Unit],
    exclusions: &[Exclusion],
    dwell_ordering: &[DwellOrdering],
    warnings: &mut Vec<Warning>,
) -> Result<Vec<search::Unit>, Box<ResolverOutput>> {
    let mut searchable: Vec<search::Unit> = Vec::new();
    for unit in units {
        if !unit.options.is_empty() {
            searchable.push(unit.clone());
            continue;
        }
        let is_group = unit.slot_indices.len() > 1
            || input
                .choose_one_groups
                .iter()
                .any(|group| group.id == unit.id);
        let essential = unit
            .slot_indices
            .iter()
            .any(|&index| input.slots[index].essential);
        if essential {
            let (constraint, slot_id, detail) = if is_group {
                (
                    InfeasibleConstraint::ChooseOneUnsatisfiable,
                    None,
                    format!(
                        "choose-one group {} has no eligible candidate in any alternative ({})",
                        unit.id,
                        unit.slot_indices
                            .iter()
                            .map(|&index| input.slots[index].id.as_str())
                            .collect::<Vec<_>>()
                            .join(", ")
                    ),
                )
            } else {
                (
                    InfeasibleConstraint::NoEligibleCandidate,
                    Some(unit.id.clone()),
                    format!("essential slot {} has no eligible candidate", unit.id),
                )
            };
            return Err(Box::new(ResolverOutput::Infeasible {
                schema_version: SUPPORTED_SCHEMA_VERSION,
                infeasibility: Infeasibility {
                    constraint,
                    slot_id,
                    detail,
                },
                diagnostics: Diagnostics {
                    exclusions: exclusions.to_vec(),
                    dwell_ordering: dwell_ordering.to_vec(),
                    search: SearchStats {
                        nodes_visited: 0,
                        assignments_evaluated: 0,
                        node_budget: input.settings.node_budget,
                        budget_bound: false,
                        exhaustive: false,
                        pruned_spinal: 0,
                        pruned_required_pattern: 0,
                        pruned_bound: 0,
                    },
                    quality_key: None,
                    search_order: Vec::new(),
                    limitations: Vec::new(),
                },
                warnings: warnings.clone(),
            }));
        }
        warnings.push(Warning {
            code: if is_group {
                "choose_one_group_skipped_no_eligible_candidate".to_string()
            } else {
                "slot_skipped_no_eligible_candidate".to_string()
            },
            message: format!(
                "non-essential {} {} skipped: no eligible candidate",
                if is_group { "choose-one group" } else { "slot" },
                unit.id
            ),
            slot_id: if is_group {
                None
            } else {
                Some(unit.id.clone())
            },
        });
    }

    Ok(searchable)
}

/// Weekly volume ledger from the winning evaluation's session sets.
fn volume_ledger(
    input: &ResolverInput,
    evaluation: &evaluator::Evaluation,
) -> Vec<VolumeLedgerEntry> {
    let volume_ledger: Vec<VolumeLedgerEntry> = input
        .constraints
        .volume
        .groups
        .iter()
        .map(|group| {
            let session = evaluation
                .session_sets
                .get(&group.group)
                .copied()
                .unwrap_or(0.0);
            let after = group.done_sets + session;
            let half_width = (input.constraints.volume.tolerance * group.target_sets)
                .max(input.constraints.volume.band_min_sets);
            let band_low = group.target_sets - half_width;
            let band_high = group.target_sets + half_width;
            VolumeLedgerEntry {
                group: group.group.clone(),
                target_sets: group.target_sets,
                done_before_sets: group.done_sets,
                session_sets: session,
                after_sets: after,
                band_low_sets: band_low,
                band_high_sets: band_high,
                position: if after < band_low - evaluator::EPSILON {
                    BandPosition::Under
                } else if after > band_high + evaluator::EPSILON {
                    BandPosition::Over
                } else {
                    BandPosition::Within
                },
            }
        })
        .collect();
    volume_ledger
}

/// Classify why no feasible assignment exists: budget, required
/// coverage (ignoring spinal), or the spinal cap.
fn classify_infeasibility(
    input: &ResolverInput,
    searchable: &[search::Unit],
    stats: SearchStats,
    warnings: &mut Vec<Warning>,
) -> (InfeasibleConstraint, String) {
    let (constraint, detail) = if stats.budget_bound {
        warnings.push(Warning {
            code: "search_budget_bound".to_string(),
            message: format!(
                "node budget {} bound the search before any complete assignment",
                stats.node_budget
            ),
            slot_id: None,
        });
        (
            InfeasibleConstraint::SearchBudgetExhausted,
            format!(
                "node budget {} exhausted with no complete feasible assignment reached",
                stats.node_budget
            ),
        )
    } else {
        // Required coverage ignoring spinal: if even the
        // option sets cannot match required patterns to
        // distinct units, that is the binding constraint.
        let required = &input.constraints.required_patterns;
        let adjacency: Vec<Vec<usize>> = required
            .iter()
            .map(|pattern| {
                searchable
                    .iter()
                    .enumerate()
                    .filter(|(_, unit)| {
                        unit.options.iter().any(|choice| {
                            evaluator::covers(
                                &input.slots[choice.slot_index].candidates[choice.candidate_index],
                                pattern,
                            )
                        })
                    })
                    .map(|(index, _)| index)
                    .collect()
            })
            .collect();
        let matched = evaluator::max_matching(&adjacency, searchable.len());
        let uncovered: Vec<&str> = required
            .iter()
            .zip(&matched)
            .filter(|(_, unit)| unit.is_none())
            .map(|(pattern, _)| pattern.as_str())
            .collect();
        if uncovered.is_empty() {
            (
                InfeasibleConstraint::SpinalCap,
                format!(
                    "no assignment fits the weekly spinal cap {:.3} with {:.3} already spent (per-exposure units; {} partial assignments pruned on spinal)",
                    input.constraints.spinal.cap,
                    input.constraints.spinal.spent,
                    stats.pruned_spinal
                ),
            )
        } else {
            (
                InfeasibleConstraint::RequiredPatternUncovered,
                format!(
                    "required patterns cannot be covered by distinct slots: {}",
                    uncovered.join(", ")
                ),
            )
        }
    };
    (constraint, detail)
}

/// Re-evaluate the search winner in full for its breakdown,
/// warnings and ledger. Search compared allocation-light key cores;
/// the full evaluator derives its key from the same core, so this
/// cannot disagree with the search ordering. An `Err` would mean
/// search and evaluator diverged on hard feasibility; it is surfaced
/// as typed infeasibility rather than panicking.
fn evaluate_best(
    input: &ResolverInput,
    best: Option<&(Vec<search::Choice>, evaluator::KeyCore)>,
) -> Option<Result<evaluator::Evaluation, Infeasibility>> {
    best.map(|(choices, _core)| {
        let chosen: Vec<Chosen<'_>> = choices
            .iter()
            .map(|choice| Chosen {
                slot: &input.slots[choice.slot_index],
                candidate: &input.slots[choice.slot_index].candidates[choice.candidate_index],
                rank: choice.rank,
            })
            .collect();
        evaluator::evaluate(input, &chosen)
    })
}

/// Resolve one session document (schema version already checked by
/// the caller, re-checked here for hand-built documents).
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown version,
/// [`ResolveError::InvalidInput`] for a structurally malformed
/// document. Hard-constraint failure is *not* an error: it is the
/// `infeasible` output variant.
pub fn resolve_document(input: &ResolverInput) -> Result<ResolverOutput, ResolveError> {
    if input.schema_version != SUPPORTED_SCHEMA_VERSION {
        return Err(ResolveError::UnsupportedSchemaVersion {
            found: serde_json::json!(input.schema_version),
            supported: vec![SUPPORTED_SCHEMA_VERSION],
        });
    }
    validate(input)?;

    let (ordered, exclusions, dwell_ordering, mut warnings) = eligibility_and_dwell(input);

    let units = search::build_units(input, &ordered);
    let searchable =
        match searchable_units(input, &units, &exclusions, &dwell_ordering, &mut warnings) {
            Ok(searchable) => searchable,
            Err(output) => return Ok(*output),
        };

    let result = search::search(input, &searchable);
    let diagnostics_base = |quality_key, limitations| Diagnostics {
        exclusions: exclusions.clone(),
        dwell_ordering: dwell_ordering.clone(),
        search: result.stats,
        quality_key,
        search_order: result.order.clone(),
        limitations,
    };

    let best_evaluation = evaluate_best(input, result.best.as_ref());
    if let Some(Err(infeasibility)) = best_evaluation {
        return Ok(ResolverOutput::Infeasible {
            schema_version: SUPPORTED_SCHEMA_VERSION,
            infeasibility,
            diagnostics: diagnostics_base(None, Vec::new()),
            warnings,
        });
    }
    if let (Some((choices, _core)), Some(Ok(evaluation))) = (result.best, best_evaluation) {
        if result.stats.budget_bound {
            warnings.push(Warning {
                    code: "search_budget_bound".to_string(),
                    message: format!(
                        "node budget {} bound the search; assignment is best-so-far, not proven optimal",
                        result.stats.node_budget
                    ),
                    slot_id: None,
                });
        }
        warnings.push(Warning {
            code: "loads_stubbed_p2".to_string(),
            message:
                "selection is real (P1); loads, warm-ups and top-set structure are stubbed until P2"
                    .to_string(),
            slot_id: None,
        });
        warnings.extend(evaluation.warnings.iter().cloned());

        let assignment: Vec<SlotAssignment> = choices
            .iter()
            .map(|choice| {
                let slot = &input.slots[choice.slot_index];
                let candidate = &slot.candidates[choice.candidate_index];
                SlotAssignment {
                    slot_id: slot.id.clone(),
                    exercise_id: candidate.exercise_id.clone(),
                    sets: slot.scheme.sets,
                    reps_low: slot.scheme.reps_low,
                    reps_high: slot.scheme.reps_high,
                    rir_low: slot.scheme.rir_low,
                    rir_high: slot.scheme.rir_high,
                    // P2 stub: never invented, always explained.
                    load_kg: None,
                    load_unknown_reason: Some("loads_stubbed_p2".to_string()),
                    warmups: Vec::new(),
                    top_set: None,
                }
            })
            .collect();
        let volume_ledger = volume_ledger(input, &evaluation);
        let limitations = evaluation.breakdown.limitations.clone();
        Ok(ResolverOutput::Resolved {
            schema_version: SUPPORTED_SCHEMA_VERSION,
            assignment,
            volume_ledger,
            time_estimate_minutes: evaluation.breakdown.time_estimate_minutes,
            diagnostics: diagnostics_base(Some(evaluation.breakdown), limitations),
            warnings,
        })
    } else {
        let (constraint, detail) =
            classify_infeasibility(input, &searchable, result.stats, &mut warnings);
        Ok(ResolverOutput::Infeasible {
            schema_version: SUPPORTED_SCHEMA_VERSION,
            infeasibility: Infeasibility {
                constraint,
                slot_id: None,
                detail,
            },
            diagnostics: diagnostics_base(None, Vec::new()),
            warnings,
        })
    }
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{ChooseOneGroup, Role};
    use crate::test_support::{candidate, input, slot};

    fn resolved(output: ResolverOutput) -> (Vec<String>, Diagnostics, Vec<Warning>) {
        match output {
            ResolverOutput::Resolved {
                assignment,
                diagnostics,
                warnings,
                ..
            } => (
                assignment
                    .iter()
                    .map(|a| format!("{}={}", a.slot_id, a.exercise_id))
                    .collect(),
                diagnostics,
                warnings,
            ),
            other => panic!("expected resolved, got {other:?}"),
        }
    }

    #[test]
    fn essential_empty_is_typed_infeasible_non_essential_skips() {
        let mut doc = input();
        let mut vetoed = candidate("a", "squat");
        vetoed.vetoed = true;
        doc.slots[0].candidates = vec![vetoed];
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible { infeasibility, .. } => {
                assert_eq!(
                    infeasibility.constraint,
                    InfeasibleConstraint::NoEligibleCandidate
                );
                assert_eq!(infeasibility.slot_id.as_deref(), Some("main"));
            }
            other => panic!("expected infeasible, got {other:?}"),
        }

        // Same empty pool on a non-essential slot: skipped + warning,
        // session still resolves.
        let mut doc = input();
        let mut vetoed = candidate("x", "core");
        vetoed.vetoed = true;
        doc.slots
            .push(slot("core", Role::Accessory, false, vec![vetoed]));
        let (assignment, _, warnings) = resolved(resolve_document(&doc).unwrap());
        assert_eq!(assignment.len(), 1);
        assert!(warnings
            .iter()
            .any(|w| w.code == "slot_skipped_no_eligible_candidate"));
    }

    #[test]
    fn choose_one_group_essential_empty_is_typed() {
        let mut doc = input();
        let mut vetoed_a = candidate("x", "core");
        vetoed_a.vetoed = true;
        let mut vetoed_b = candidate("y", "core");
        vetoed_b.vetoed = true;
        doc.slots
            .push(slot("core_a", Role::Accessory, true, vec![vetoed_a]));
        doc.slots
            .push(slot("core_b", Role::Accessory, false, vec![vetoed_b]));
        doc.choose_one_groups = vec![ChooseOneGroup {
            id: "core".into(),
            slot_ids: vec!["core_a".into(), "core_b".into()],
        }];
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible { infeasibility, .. } => {
                assert_eq!(
                    infeasibility.constraint,
                    InfeasibleConstraint::ChooseOneUnsatisfiable
                );
            }
            other => panic!("expected infeasible, got {other:?}"),
        }
    }

    #[test]
    fn spinal_and_required_infeasibility_are_distinguished() {
        // Spinal: spent already over cap.
        let mut doc = input();
        doc.constraints.spinal.spent = 7.0;
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible { infeasibility, .. } => {
                assert_eq!(infeasibility.constraint, InfeasibleConstraint::SpinalCap);
            }
            other => panic!("expected infeasible, got {other:?}"),
        }
        // Required: no candidate covers the required pattern.
        let mut doc = input();
        doc.constraints.required_patterns = vec!["hinge".into()];
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible { infeasibility, .. } => {
                assert_eq!(
                    infeasibility.constraint,
                    InfeasibleConstraint::RequiredPatternUncovered
                );
                assert!(infeasibility.detail.contains("hinge"));
            }
            other => panic!("expected infeasible, got {other:?}"),
        }
    }

    #[test]
    fn budget_exhausted_without_assignment_is_typed() {
        let mut doc = input();
        doc.settings.node_budget = 0;
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible {
                infeasibility,
                diagnostics,
                ..
            } => {
                assert_eq!(
                    infeasibility.constraint,
                    InfeasibleConstraint::SearchBudgetExhausted
                );
                assert!(diagnostics.search.budget_bound);
            }
            other => panic!("expected infeasible, got {other:?}"),
        }
    }

    #[test]
    fn loads_are_stubbed_clearly_and_selection_is_real() {
        let doc = input();
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Resolved {
                assignment,
                diagnostics,
                warnings,
                ..
            } => {
                assert_eq!(assignment.len(), 1);
                assert_eq!(assignment[0].load_kg, None);
                assert_eq!(
                    assignment[0].load_unknown_reason.as_deref(),
                    Some("loads_stubbed_p2")
                );
                assert!(assignment[0].warmups.is_empty());
                assert!(assignment[0].top_set.is_none());
                assert!(warnings.iter().any(|w| w.code == "loads_stubbed_p2"));
                assert!(diagnostics.quality_key.is_some());
                assert_eq!(diagnostics.search_order, vec!["main"]);
                assert!(diagnostics.search.exhaustive);
            }
            other => panic!("expected resolved, got {other:?}"),
        }
    }

    #[test]
    fn malformed_documents_are_invalid_input_not_infeasible() {
        let mut doc = input();
        doc.slots.push(doc.slots[0].clone());
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
        let mut doc = input();
        doc.choose_one_groups = vec![ChooseOneGroup {
            id: "core".into(),
            slot_ids: vec!["missing".into()],
        }];
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
    }
}

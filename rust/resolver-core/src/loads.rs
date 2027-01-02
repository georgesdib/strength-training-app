//! Load solving: every load shape through one validated fact.
//!
//! e1RM work inverts Epley at reps-low, rounded **down** to the
//! equipment increment: rounding up would silently exceed the
//! target RIR. One rule everywhere (owner decision): reps-low,
//! scheme range preserved in output.
//!
//! Every other shape (schema v15, issue #105) is a typed load
//! fact derived in `prepare` — bodyweight, power/quality-stop,
//! double progression, time-based, not-loadable, latest-load
//! reuse, explicit unknown. The core validates the fact against
//! the slot/candidate facts, recomputes its base load from the
//! stated evidence, and applies the combined modifier ratio
//! itself. A load is never accepted on trust and never invented:
//! no basis is a null load with a typed reason.

use crate::evaluator::EPSILON;
use crate::input::{
    Candidate, LoadFactKind, LoadSource, LoadUnknownReason, ProgressionDecision, SlotInput,
};
use crate::modifiers::Adjusted;
use crate::rir::WorkingRir;

/// Precision used when the equipment increment is unknown: loads
/// round down to 10 g. Mechanism, not policy — it bounds
/// representation error conservatively (never up) when the
/// adapter could not supply an increment; a known increment
/// always wins. One definition for every solver path, so the
/// main solve, top set and warm-up ramp cannot drift apart.
pub const UNKNOWN_INCREMENT_KG: f64 = 0.01;

/// Round down to `increment`; non-positive increment leaves value as-is.
#[must_use]
pub fn round_down(value: f64, increment: f64) -> f64 {
    if increment <= 0.0 || !value.is_finite() {
        return value;
    }
    ((value + EPSILON) / increment).floor() * increment
}

/// The Epley divisor: the methodology's defining constant, not a tunable
/// threshold. It does not belong in YAML; changing it would
/// change what e1RM means. Named once here so no call site
/// restates the formula with its own literal.
const EPLEY_DIVISOR: f64 = 30.0;

/// Epley denominator for `reps` at `rir`: load is e1RM divided
/// by this, and every re-solve ratio in the core is a quotient
/// of two denominators (or their reciprocals), never a restated
/// formula. Kept in denominator form so the arithmetic is the
/// division the methodology states, bit for bit.
/// The one Epley denominator identity, on recorded
/// (fractional) reps/RIR: history evidence states recorded
/// cells, not targets. The typed form below delegates here, so
/// the formula exists exactly once.
#[must_use]
pub fn epley_denominator_f64(reps: f64, rir: f64) -> f64 {
    1.0 + (reps + rir) / EPLEY_DIVISOR
}

/// Typed form of [`epley_denominator_f64`] for a scheme's
/// integer reps at a working RIR target.
#[must_use]
pub fn epley_denominator(reps: u32, rir: WorkingRir) -> f64 {
    epley_denominator_f64(f64::from(reps), f64::from(rir.get()))
}

#[must_use]
pub fn epley_fraction(reps: u32, rir: WorkingRir) -> f64 {
    1.0 / epley_denominator(reps, rir)
}

/// Epley inversion: load for `reps` at `rir` from an e1RM target.
/// The /30 is the methodology's defining constant (the same identity
/// the documented solver uses), not a tunable threshold: it does not
/// belong in YAML, and changing it would change what e1RM means.
#[must_use]
pub fn epley_load(e1rm_kg: f64, reps: u32, rir: WorkingRir) -> f64 {
    e1rm_kg / epley_denominator(reps, rir)
}

/// Solved load for one winning slot.
#[derive(Debug, Clone, PartialEq)]
pub struct SolvedLoad {
    pub load_kg: Option<f64>,
    pub unknown_reason: Option<String>,
    pub needs_load_basis: bool,
    pub adjusted: Option<Adjusted>,
    pub effective_rir: Option<WorkingRir>,
}

/// Equipment increment a load fact's base is rounded to: the
/// load increment when the candidate states one, else the
/// rounding increment stated for every candidate (schema v21:
/// a non-loadable candidate's base rounds to its equipment
/// increment, not to a compiled precision).
#[must_use]
pub fn fact_increment(candidate: &Candidate) -> f64 {
    candidate
        .load_increment_kg
        .filter(|inc| *inc > 0.0)
        .unwrap_or(if candidate.rounding_increment_kg > 0.0 {
            candidate.rounding_increment_kg
        } else {
            UNKNOWN_INCREMENT_KG
        })
}

/// The base load a fact's evidence supports, recomputed by the
/// core. `None` is an explicit unknown, not a missing value.
/// Assumes the shape checks in [`validate_load_fact`] passed for
/// the fields this reads.
#[must_use]
pub fn expected_base_load(candidate: &Candidate) -> Option<f64> {
    let fact = &candidate.load_fact;
    let inc = fact_increment(candidate);
    match fact.kind {
        LoadFactKind::E1rm | LoadFactKind::Unknown => None,
        LoadFactKind::Bodyweight => Some(0.0),
        // Implement power work never restates a prior load as a
        // target; bodyweight power work is zero by definition.
        LoadFactKind::PowerQuality => {
            if candidate.bodyweight {
                Some(0.0)
            } else {
                None
            }
        }
        LoadFactKind::TimeBased => {
            if candidate.bodyweight {
                Some(0.0)
            } else {
                fact.prior_load_kg.map(|prior| round_down(prior, inc))
            }
        }
        LoadFactKind::DoubleProgression => match fact.prior_load_kg {
            None if candidate.bodyweight => Some(0.0),
            None => None,
            Some(prior) if candidate.bodyweight && prior == 0.0 => Some(0.0),
            Some(prior) => {
                let raw = match fact.decision {
                    Some(ProgressionDecision::AddIncrement) => prior + inc,
                    _ => prior,
                };
                Some(round_down(raw, inc))
            }
        },
        LoadFactKind::NotLoadable | LoadFactKind::LatestLoad => {
            fact.prior_load_kg.map(|prior| round_down(prior, inc))
        }
    }
}

/// Validate one candidate's load fact against the slot scheme and
/// candidate facts. Returns the first inconsistency as a message
/// naming the slot, exercise and rule; the caller maps it to
/// typed invalid input, so an unsupported or malformed shape
/// refuses explicitly instead of resolving on a guessed load.
///
/// # Errors
///
/// Returns a message naming the slot, exercise and violated rule
/// when the fact is inconsistent with the scheme, taxonomy, basis,
/// evidence, decision, unknown reason, or recomputed base load.
#[allow(clippy::too_many_lines)] // one exhaustive shape-validation table
pub fn validate_load_fact(slot: &SlotInput, candidate: &Candidate) -> Result<(), String> {
    let fact = &candidate.load_fact;
    let scheme = &slot.scheme;
    let err = |rule: &str| -> String {
        format!(
            "invalid load fact for slot {:?} exercise {:?}: {rule}",
            slot.id, candidate.exercise_id
        )
    };
    for (name, value) in [
        ("base_load_kg", fact.base_load_kg),
        ("prior_load_kg", fact.prior_load_kg),
    ] {
        if let Some(value) = value {
            if !value.is_finite() || value < 0.0 {
                return Err(err(&format!("{name} must be finite and non-negative")));
            }
        }
    }
    if let Some(inc) = candidate.load_increment_kg {
        if !inc.is_finite() || inc <= 0.0 {
            return Err(err("load_increment_kg must be finite and positive"));
        }
    }
    // Evidence provenance travels with the prior load it names.
    match (&fact.prior_load_kg, &fact.evidence_ref) {
        (Some(_), Some(reference)) if !reference.trim().is_empty() => {}
        (None, None) => {}
        _ => {
            return Err(err(
                "evidence_ref must be present and non-empty exactly when prior_load_kg is",
            ))
        }
    }
    // A progression decision belongs to double progression alone.
    match (fact.kind, fact.decision) {
        (LoadFactKind::DoubleProgression, Some(_)) => {}
        (LoadFactKind::DoubleProgression, None) => {
            return Err(err("double_progression requires a hold/add decision"))
        }
        (_, Some(_)) => return Err(err("decision is only valid for double_progression")),
        (_, None) => {}
    }
    // Unknown reason present exactly when a non-e1RM fact has no base.
    match (fact.kind, fact.base_load_kg, fact.unknown_reason) {
        (LoadFactKind::E1rm, _, Some(_)) => return Err(err("e1rm fact carries no unknown_reason")),
        (_, None, None) if fact.kind != LoadFactKind::E1rm => {
            return Err(err("a fact with no base load requires unknown_reason"))
        }
        (_, Some(_), Some(_)) => return Err(err("unknown_reason requires no base load")),
        _ => {}
    }
    if candidate.top_set_would_apply == Some(true) && fact.kind != LoadFactKind::E1rm {
        return Err(err(
            "top_set_would_apply requires an e1rm load fact; supplied shapes have no top set",
        ));
    }
    let power = scheme.power;
    match fact.kind {
        LoadFactKind::E1rm => {
            if power || scheme.load_source != LoadSource::E1rm {
                return Err(err("e1rm fact requires a non-power e1rm scheme"));
            }
            if !candidate.loadable || candidate.time_based {
                return Err(err(
                    "e1rm fact requires a loadable, non-time-based exercise",
                ));
            }
            if candidate.e1rm_basis.is_none() {
                return Err(err("e1rm fact requires an e1rm basis"));
            }
            if fact.base_load_kg.is_some() || fact.prior_load_kg.is_some() {
                return Err(err(
                    "e1rm fact carries no base/prior load; the core solves it",
                ));
            }
        }
        LoadFactKind::Bodyweight => {
            if power || candidate.time_based {
                return Err(err(
                    "bodyweight fact requires a non-power, non-time exercise",
                ));
            }
            if !candidate.bodyweight {
                return Err(err("bodyweight fact requires a bodyweight exercise"));
            }
        }
        LoadFactKind::PowerQuality => {
            if !power {
                return Err(err("power_quality fact requires a power scheme"));
            }
            if scheme
                .quality_stop
                .as_deref()
                .is_none_or(|stop| stop.trim().is_empty())
            {
                return Err(err("power_quality fact requires a quality_stop rule"));
            }
            if fact
                .unknown_reason
                .is_some_and(|reason| reason != LoadUnknownReason::PowerQualityStopNoLoadTarget)
            {
                return Err(err(
                    "power_quality unknown reason must be power_quality_stop_no_load_target",
                ));
            }
            if candidate.bodyweight && fact.base_load_kg != Some(0.0) {
                return Err(err("bodyweight power work has a zero base load"));
            }
            if !candidate.bodyweight && fact.base_load_kg.is_some() {
                return Err(err(
                    "implement power work has no load target; base must be unknown",
                ));
            }
        }
        LoadFactKind::DoubleProgression => {
            if power || candidate.time_based || scheme.load_source != LoadSource::DoubleProgression
            {
                return Err(err(
                    "double_progression fact requires a non-power, non-time double-progression scheme",
                ));
            }
            if !candidate.loadable && !candidate.bodyweight {
                return Err(err(
                    "a not-loadable non-bodyweight exercise uses the not_loadable fact",
                ));
            }
            if fact
                .unknown_reason
                .is_some_and(|reason| reason != LoadUnknownReason::NoWorkingHistory)
            {
                return Err(err(
                    "double_progression unknown reason must be no_working_history",
                ));
            }
        }
        LoadFactKind::TimeBased => {
            if power || !candidate.time_based {
                return Err(err(
                    "time_based fact requires a non-power scheme and a time-based exercise",
                ));
            }
            if fact
                .unknown_reason
                .is_some_and(|reason| reason != LoadUnknownReason::NoWorkingHistory)
            {
                return Err(err("time_based unknown reason must be no_working_history"));
            }
        }
        LoadFactKind::NotLoadable => {
            if power || candidate.time_based || candidate.loadable || candidate.bodyweight {
                return Err(err(
                    "not_loadable fact requires a non-power, non-time, not-loadable, non-bodyweight exercise",
                ));
            }
            if fact
                .unknown_reason
                .is_some_and(|reason| reason != LoadUnknownReason::NoWorkingHistory)
            {
                return Err(err(
                    "not_loadable unknown reason must be no_working_history",
                ));
            }
        }
        LoadFactKind::LatestLoad => {
            if power || candidate.time_based || scheme.load_source != LoadSource::E1rm {
                return Err(err(
                    "latest_load fact requires a non-power, non-time e1rm scheme",
                ));
            }
            if !candidate.loadable {
                return Err(err("latest_load fact requires a loadable exercise"));
            }
            if candidate.e1rm_basis.is_some() {
                return Err(err("latest_load fact requires no e1rm basis; use e1rm"));
            }
            if fact.prior_load_kg.is_none() {
                return Err(err("latest_load fact requires a prior working load"));
            }
        }
        LoadFactKind::Unknown => {
            if fact.base_load_kg.is_some() || fact.prior_load_kg.is_some() {
                return Err(err("unknown fact carries no base/prior load"));
            }
            match fact.unknown_reason {
                Some(LoadUnknownReason::NoE1rmBasis) => {
                    if power || scheme.load_source != LoadSource::E1rm {
                        return Err(err("no_e1rm_basis requires a non-power e1rm scheme"));
                    }
                    if candidate.e1rm_basis.is_some() {
                        return Err(err("no_e1rm_basis requires no e1rm basis"));
                    }
                }
                Some(LoadUnknownReason::BodyweightSourceMismatch) => {
                    if scheme.load_source != LoadSource::Bodyweight || candidate.bodyweight {
                        return Err(err(
                            "bodyweight_source_mismatch requires a bodyweight scheme on a non-bodyweight exercise",
                        ));
                    }
                }
                _ => {
                    return Err(err(
                        "unknown fact reason must be no_e1rm_basis or bodyweight_source_mismatch",
                    ))
                }
            }
        }
    }
    // The stated base must be the base the evidence supports.
    if fact.kind != LoadFactKind::E1rm {
        let expected = expected_base_load(candidate);
        let matches = match (fact.base_load_kg, expected) {
            (None, None) => true,
            (Some(stated), Some(recomputed)) => (stated - recomputed).abs() <= 1e-9,
            _ => false,
        };
        if !matches {
            return Err(err(&format!(
                "base_load_kg {:?} disagrees with the evidence-recomputed base {:?}",
                fact.base_load_kg, expected
            )));
        }
    }
    Ok(())
}

/// Solve the working load for the winning candidate. `adjusted` is
/// the post-reduction e1RM (flare/continuity, injury/per-lift
/// factor, deload ratio) when a basis exists, `effective_rir` the
/// final RIR from `programme::reduce_slot`, and
/// `supplied_load_ratio` the combined modifier ratio for an
/// supplied base load. The load is solved at the effort
/// actually prescribed, never the scheme RIR the reductions
/// already moved; a supplied base is scaled by the ratio and
/// rounded down here, in the core, so no caller scales it again.
#[must_use]
pub fn solve(
    slot: &SlotInput,
    candidate: &Candidate,
    adjusted: Option<Adjusted>,
    effective_rir: Option<WorkingRir>,
    supplied_load_ratio: f64,
) -> SolvedLoad {
    let scheme = &slot.scheme;
    let fact = &candidate.load_fact;
    let inc = candidate
        .load_increment_kg
        .filter(|inc| *inc > 0.0)
        .unwrap_or(UNKNOWN_INCREMENT_KG);
    if fact.kind == LoadFactKind::E1rm {
        let Some(adj) = adjusted else {
            // Validation requires a basis for an e1rm fact; a
            // missing adjusted value is still an explicit unknown,
            // never an invented load.
            return SolvedLoad {
                load_kg: None,
                unknown_reason: Some(LoadUnknownReason::NoE1rmBasis.as_str().into()),
                needs_load_basis: true,
                adjusted: None,
                effective_rir,
            };
        };
        let rir = effective_rir.unwrap_or(WorkingRir::ZERO);
        let load = round_down(epley_load(adj.e1rm_kg, scheme.reps_low, rir), inc);
        return SolvedLoad {
            load_kg: Some(load),
            unknown_reason: None,
            needs_load_basis: false,
            adjusted: Some(adj),
            effective_rir: Some(rir),
        };
    }
    let (load_kg, unknown_reason) = match fact.base_load_kg {
        Some(base) => (Some(round_down(base * supplied_load_ratio, inc)), None),
        None => (
            None,
            fact.unknown_reason
                .map(|reason| reason.as_str().to_string()),
        ),
    };
    SolvedLoad {
        load_kg,
        needs_load_basis: fact.unknown_reason == Some(LoadUnknownReason::NoE1rmBasis),
        unknown_reason,
        adjusted,
        // Power work has no RIR target; the quality stop governs.
        effective_rir: if scheme.power { None } else { effective_rir },
    }
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{E1rmBasis, Role};
    use crate::modifiers;
    use crate::test_support::{candidate, input, rir, slot};

    #[test]
    fn epley_and_rounding_down() {
        assert!((epley_load(200.0, 5, rir(2)) - 162.162).abs() < 0.01);
        assert_eq!(round_down(162.16, 2.5), 160.0);
        assert_eq!(round_down(100.0, 0.0), 100.0);
    }

    #[test]
    fn unknown_basis_needs_load_basis_not_invented() {
        let doc = input();
        let s = slot("main", Role::Main, true, vec![candidate("a", "squat")]);
        let mut c = candidate("a", "squat");
        c.load_fact.kind = crate::input::LoadFactKind::Unknown;
        c.load_fact.unknown_reason = Some(crate::input::LoadUnknownReason::NoE1rmBasis);
        let solved = solve(&s, &c, None, Some(rir(2)), 1.0);
        assert_eq!(solved.load_kg, None);
        assert!(solved.needs_load_basis);
        let _ = doc;
    }

    #[test]
    fn solved_load_never_exceeds_epley() {
        let doc = input();
        let s = slot("main", Role::Main, true, vec![candidate("a", "squat")]);
        let mut c = candidate("a", "squat");
        c.load_fact.kind = crate::input::LoadFactKind::E1rm;
        c.load_fact.unknown_reason = None;
        c.e1rm_basis = Some(E1rmBasis {
            kg: 200.0,
            quality: crate::input::E1rmQuality::Ok,
            age_days: Some(1),
            selector: crate::input::E1rmSelector::Median,
            reference: "set:s1/1".to_string(),
            source_sets: Some(1),
            decay_factor: 1.0,
            above_typical: None,
        });
        let adj = modifiers::adjust(200.0, &s, &c, &doc.modifiers, &doc.settings.modifiers);
        let solved = solve(&s, &c, Some(adj), Some(rir(2)), 1.0);
        assert_eq!(solved.load_kg, Some(160.0));
        assert!(solved.load_kg.unwrap() <= epley_load(200.0, 5, rir(2)));
    }
    fn fact(
        kind: LoadFactKind,
        base: Option<f64>,
        prior: Option<f64>,
        decision: Option<ProgressionDecision>,
        reason: Option<LoadUnknownReason>,
    ) -> crate::input::LoadFact {
        crate::input::LoadFact {
            kind,
            base_load_kg: base,
            prior_load_kg: prior,
            decision,
            evidence_ref: prior.map(|_| "set:2027-01-01/1".to_string()),
            unknown_reason: reason,
        }
    }

    #[test]
    fn supplied_shapes_validate_and_scale_in_core() {
        // Double progression add-increment: base recomputed from
        // prior + increment, then scaled by the modifier ratio.
        let mut s = slot("acc", Role::Accessory, false, vec![]);
        s.scheme.load_source = LoadSource::DoubleProgression;
        let mut c = candidate("row", "horizontal_pull");
        c.load_fact = fact(
            LoadFactKind::DoubleProgression,
            Some(50.0),
            Some(47.5),
            Some(ProgressionDecision::AddIncrement),
            None,
        );
        validate_load_fact(&s, &c).unwrap();
        let solved = solve(&s, &c, None, Some(rir(2)), 0.9);
        assert_eq!(solved.load_kg, Some(45.0));

        // Bodyweight: zero base, ratio cannot invent load.
        s.scheme.load_source = LoadSource::Bodyweight;
        c.bodyweight = true;
        c.load_fact = fact(LoadFactKind::Bodyweight, Some(0.0), None, None, None);
        validate_load_fact(&s, &c).unwrap();
        assert_eq!(solve(&s, &c, None, Some(rir(2)), 0.9).load_kg, Some(0.0));
        // A bodyweight exercise in an e1rm/default slot keeps the zero
        // bodyweight fact; the slot source is not the fact authority.
        s.scheme.load_source = LoadSource::E1rm;
        validate_load_fact(&s, &c).unwrap();
        assert_eq!(solve(&s, &c, None, Some(rir(2)), 0.9).load_kg, Some(0.0));
        s.scheme.load_source = LoadSource::Bodyweight;

        // Power implement work: explicit unknown, no RIR target.
        s.scheme.power = true;
        s.scheme.quality_stop = Some("stop when quality drops".into());
        c.bodyweight = false;
        c.load_fact = fact(
            LoadFactKind::PowerQuality,
            None,
            None,
            None,
            Some(LoadUnknownReason::PowerQualityStopNoLoadTarget),
        );
        validate_load_fact(&s, &c).unwrap();
        let solved = solve(&s, &c, None, Some(rir(2)), 1.0);
        assert_eq!(solved.load_kg, None);
        assert_eq!(solved.effective_rir, None);

        // Time-based latest load and latest-load reuse restate
        // the prior load, scaled once by the ratio.
        s.scheme.power = false;
        s.scheme.load_source = LoadSource::E1rm;
        c.time_based = true;
        c.load_fact = fact(LoadFactKind::TimeBased, Some(40.0), Some(40.0), None, None);
        validate_load_fact(&s, &c).unwrap();
        assert_eq!(solve(&s, &c, None, Some(rir(2)), 1.0).load_kg, Some(40.0));
        c.time_based = false;
        c.load_fact = fact(LoadFactKind::LatestLoad, Some(80.0), Some(80.0), None, None);
        validate_load_fact(&s, &c).unwrap();
        assert_eq!(solve(&s, &c, None, Some(rir(2)), 0.95).load_kg, Some(75.0));
    }

    #[test]
    fn invalid_load_facts_refuse() {
        let mut s = slot("acc", Role::Accessory, false, vec![]);
        s.scheme.load_source = LoadSource::DoubleProgression;
        let mut c = candidate("row", "horizontal_pull");
        // Base disagrees with the evidence.
        c.load_fact = fact(
            LoadFactKind::DoubleProgression,
            Some(99.0),
            Some(47.5),
            Some(ProgressionDecision::AddIncrement),
            None,
        );
        assert!(validate_load_fact(&s, &c).is_err());
        // Prior load without provenance.
        c.load_fact = fact(
            LoadFactKind::DoubleProgression,
            Some(50.0),
            Some(47.5),
            Some(ProgressionDecision::AddIncrement),
            None,
        );
        c.load_fact.evidence_ref = None;
        assert!(validate_load_fact(&s, &c).is_err());
        // e1RM fact without a basis.
        s.scheme.load_source = LoadSource::E1rm;
        c.load_fact = fact(LoadFactKind::E1rm, None, None, None, None);
        assert!(validate_load_fact(&s, &c).is_err());
        // Bodyweight fact on a non-bodyweight exercise.
        c.load_fact = fact(LoadFactKind::Bodyweight, Some(0.0), None, None, None);
        assert!(validate_load_fact(&s, &c).is_err());
    }
}

//! Load solving (P2): Epley inversion at reps-low, rounded down.
//!
//! `load = e1RM / (1 + (reps_low + RIR) / 30)`, then rounded **down** to
//! the equipment increment: rounding up would silently exceed the target
//! RIR. One rule everywhere (owner decision): reps-low, scheme range
//! preserved in output. Unknown basis is a null load, never invented.

use crate::evaluator::EPSILON;
use crate::input::{Candidate, LoadSource, SlotInput};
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
#[must_use]
pub fn epley_denominator(reps: u32, rir: WorkingRir) -> f64 {
    1.0 + f64::from(reps + rir.get()) / EPLEY_DIVISOR
}

/// Fraction of e1RM prescribed for `reps` at `rir`.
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

/// Solve the working load for the winning candidate. `adjusted` is
/// the post-reduction e1RM (flare/continuity, injury/per-lift
/// factor, deload ratio) when a basis exists, and `effective_rir`
/// the final RIR from `programme::reduce_slot` — the load is solved
/// at the effort actually prescribed, never the scheme RIR the
/// reductions already moved.
#[must_use]
pub fn solve(
    slot: &SlotInput,
    candidate: &Candidate,
    adjusted: Option<Adjusted>,
    effective_rir: Option<WorkingRir>,
) -> SolvedLoad {
    let scheme = &slot.scheme;
    if scheme.power || scheme.rir_low.is_none() {
        return SolvedLoad {
            load_kg: None,
            unknown_reason: Some("power_quality_stop_no_load_target".into()),
            needs_load_basis: false,
            adjusted,
            effective_rir: None,
        };
    }
    if !candidate.loadable || candidate.time_based {
        return SolvedLoad {
            load_kg: None,
            unknown_reason: Some("not_loadable".into()),
            needs_load_basis: false,
            adjusted,
            effective_rir,
        };
    }
    if scheme.load_source != LoadSource::E1rm {
        return SolvedLoad {
            load_kg: None,
            unknown_reason: Some("load_source_not_e1rm".into()),
            needs_load_basis: false,
            adjusted,
            effective_rir,
        };
    }
    let Some(adj) = adjusted else {
        return SolvedLoad {
            load_kg: None,
            unknown_reason: Some("no_e1rm_basis".into()),
            needs_load_basis: true,
            adjusted: None,
            effective_rir,
        };
    };
    let rir = effective_rir.unwrap_or(WorkingRir::ZERO);
    let raw = epley_load(adj.e1rm_kg, scheme.reps_low, rir);
    let inc = candidate
        .load_increment_kg
        .filter(|inc| *inc > 0.0)
        .unwrap_or(UNKNOWN_INCREMENT_KG);
    let load = round_down(raw, inc);
    SolvedLoad {
        load_kg: Some(load),
        unknown_reason: None,
        needs_load_basis: false,
        adjusted: Some(adj),
        effective_rir: Some(rir),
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
        let c = candidate("a", "squat");
        let solved = solve(&s, &c, None, Some(rir(2)));
        assert_eq!(solved.load_kg, None);
        assert!(solved.needs_load_basis);
        let _ = doc;
    }

    #[test]
    fn solved_load_never_exceeds_epley() {
        let doc = input();
        let s = slot("main", Role::Main, true, vec![candidate("a", "squat")]);
        let mut c = candidate("a", "squat");
        c.e1rm_basis = Some(E1rmBasis {
            kg: 200.0,
            quality: crate::input::E1rmQuality::Ok,
            age_days: Some(1),
            selector: "median".into(),
        });
        let adj = modifiers::adjust(200.0, &s, &c, &doc.modifiers, &doc.settings.modifiers);
        let solved = solve(&s, &c, Some(adj), Some(rir(2)));
        assert_eq!(solved.load_kg, Some(160.0));
        assert!(solved.load_kg.unwrap() <= epley_load(200.0, 5, rir(2)));
    }
}

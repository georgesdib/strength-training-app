//! Clean load modifiers (P2, issue #80 option B).
//!
//! Principles, implemented from scratch — not a port of the Python
//! modifier stack:
//!
//! * **Readiness** moves load a bounded amount per step, either way.
//! * **Deload** caps intensity (multiplier) and adds RIR: easier, not a
//!   different session. **Taper** is a smaller intensity cap.
//! * **Flare** reduces main/spinal-loading lifts and floors RIR; a mild
//!   flare only floors RIR on the main lift.
//! * **Continuity** anchors return-after-gap loads to last performance:
//!   medium/long gaps scale down, add RIR, and may not exceed the anchor
//!   e1RM by more than the supplied excess.
//! * Whatever stacks, the combined factor is clamped to supplied bounds,
//!   so no combination of signals can produce an absurd load.
//!
//! Unknown inputs are neutral and named as limitations; they are never
//! read as favourable. Every applied rule leaves a reason string.

use crate::input::{Candidate, ModifierInputs, ModifierSettings, Role, SlotInput};

/// Result of adjusting one candidate's raw e1RM basis.
#[derive(Debug, Clone, PartialEq)]
pub struct Adjusted {
    /// Adjusted e1RM target, kg.
    pub e1rm_kg: f64,
    /// Combined factor applied to the raw basis (after clamping).
    pub factor: f64,
    /// RIR to add to the scheme target.
    pub rir_add: u32,
    /// RIR floor, if a flare imposes one.
    pub rir_floor: Option<u32>,
    /// Reasons in apply order, e.g. `deload:x0.900`.
    pub reasons: Vec<String>,
    /// Unknown-input limitations, `code` strings (slot added by caller).
    pub limitations: Vec<String>,
}

/// Adjust `raw_e1rm_kg` for the winning candidate of `slot`.
///
/// Computed once for the winning assignment only — never inside search
/// evaluation (benchmark constraint, issue #80).
#[must_use]
#[allow(clippy::too_many_lines)]
pub fn adjust(
    raw_e1rm_kg: f64,
    slot: &SlotInput,
    candidate: &Candidate,
    inputs: &ModifierInputs,
    settings: &ModifierSettings,
) -> Adjusted {
    let mut factor = 1.0_f64;
    let mut rir_add = 0_u32;
    let mut rir_floor: Option<u32> = None;
    let mut reasons = Vec::new();
    let mut limitations = Vec::new();

    // Readiness: bounded steps either way.
    match inputs.readiness_step {
        Some(step) => {
            let clamped = step.clamp(
                -settings.readiness_max_steps.abs(),
                settings.readiness_max_steps.abs(),
            );
            if clamped != 0 {
                let f = 1.0 + f64::from(clamped) * settings.readiness_step_fraction;
                factor *= f;
                reasons.push(format!("readiness_step:{clamped:+}:x{f:.3}"));
            }
        }
        None => limitations.push("readiness_unknown".to_string()),
    }

    // Deload caps intensity and eases effort; taper is a smaller cap.
    match inputs.deload {
        Some(true) => {
            factor *= settings.deload_load_multiplier;
            rir_add += settings.deload_rir_add;
            reasons.push(format!(
                "deload:x{:.3}:rir+{}",
                settings.deload_load_multiplier, settings.deload_rir_add
            ));
        }
        Some(false) => {}
        None => limitations.push("deload_unknown".to_string()),
    }
    match inputs.taper {
        Some(true) => {
            factor *= settings.taper_load_multiplier;
            reasons.push(format!("taper:x{:.3}", settings.taper_load_multiplier));
        }
        Some(false) => {}
        None => limitations.push("taper_unknown".to_string()),
    }

    // Flare: full flare reduces main/spinal-loading lifts and floors RIR;
    // mild flare only floors main-lift RIR.
    let spinal_loading = candidate.spinal_cost.is_some_and(|c| c > 0.0);
    match inputs.flare_level {
        Some(level) if level >= 2 => {
            if slot.role == Role::Main || spinal_loading {
                factor *= settings.flare_load_multiplier;
                rir_floor = Some(settings.flare_rir_floor);
                reasons.push(format!(
                    "flare_level_{level}:x{:.3}:rir>={}",
                    settings.flare_load_multiplier, settings.flare_rir_floor
                ));
            }
        }
        Some(1) => {
            if slot.role == Role::Main {
                rir_floor = Some(settings.mild_flare_rir_floor);
                reasons.push(format!("mild_flare:rir>={}", settings.mild_flare_rir_floor));
            }
        }
        Some(_) => {}
        None => limitations.push("flare_unknown".to_string()),
    }

    // Continuity: anchor return-after-gap to last performance.
    let mut anchor_cap: Option<f64> = None;
    if let Some(anchor) = &candidate.continuity {
        if let Some(gap) = anchor.gap_days {
            let (mult, label) = if gap >= settings.continuity_long_gap_days {
                (settings.continuity_long_multiplier, "long")
            } else if gap >= settings.continuity_medium_gap_days {
                (settings.continuity_medium_multiplier, "medium")
            } else {
                (1.0, "short")
            };
            if label != "short" {
                factor *= mult;
                rir_add += settings.continuity_rir_bump;
                reasons.push(format!(
                    "continuity_{label}_gap_{gap}d:x{mult:.3}:rir+{}",
                    settings.continuity_rir_bump
                ));
                if let Some(anchor_e1rm) = anchor.anchor_e1rm_kg {
                    anchor_cap = Some(anchor_e1rm * (1.0 + settings.continuity_anchor_max_excess));
                }
            }
        }
    }

    // Combined bound: stacking can never produce an absurd load.
    let clamped = factor.clamp(settings.min_factor, settings.max_factor);
    if (clamped - factor).abs() > f64::EPSILON {
        reasons.push(format!("factor_clamped:{factor:.3}->{clamped:.3}"));
        factor = clamped;
    }

    let mut e1rm_kg = raw_e1rm_kg * factor;
    if let Some(cap) = anchor_cap {
        if e1rm_kg > cap {
            reasons.push(format!("continuity_anchor_cap:{cap:.1}kg"));
            e1rm_kg = cap;
        }
    }

    Adjusted {
        e1rm_kg,
        factor,
        rir_add,
        rir_floor,
        reasons,
        limitations,
    }
}

/// Effective RIR target: scheme RIR plus modifier adds, floored by flare.
#[must_use]
pub fn effective_rir(scheme_rir: Option<u32>, adjusted: &Adjusted) -> Option<u32> {
    scheme_rir.map(|rir| {
        let raised = rir + adjusted.rir_add;
        match adjusted.rir_floor {
            Some(floor) => raised.max(floor),
            None => raised,
        }
    })
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::ContinuityAnchor;
    use crate::test_support::{candidate, input, slot};

    fn setup() -> (crate::ResolverInput, SlotInput, Candidate) {
        let doc = input();
        let slot = slot("main", Role::Main, true, vec![candidate("a", "squat")]);
        let cand = candidate("a", "squat");
        (doc, slot, cand)
    }

    #[test]
    fn neutral_inputs_leave_basis_unchanged() {
        let (doc, slot, cand) = setup();
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert_eq!(adj.e1rm_kg, 200.0);
        assert!(adj.reasons.is_empty());
    }

    #[test]
    fn readiness_is_bounded_both_ways() {
        let (mut doc, slot, cand) = setup();
        doc.modifiers.readiness_step = Some(-9);
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert!((adj.factor - 0.95).abs() < 1e-9); // clamped to -2 steps
        doc.modifiers.readiness_step = Some(9);
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert!((adj.factor - 1.05).abs() < 1e-9);
    }

    #[test]
    fn deload_and_flare_stack_but_clamp() {
        let (mut doc, slot, mut cand) = setup();
        cand.spinal_cost = Some(2.0);
        doc.modifiers.deload = Some(true);
        doc.modifiers.flare_level = Some(3);
        doc.modifiers.readiness_step = Some(-2);
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert!(adj.factor >= doc.settings.modifiers.min_factor);
        assert_eq!(adj.rir_floor, Some(3));
        assert!(adj.reasons.iter().any(|r| r.starts_with("deload")));
        assert!(adj.reasons.iter().any(|r| r.starts_with("flare")));
    }

    #[test]
    fn continuity_anchors_return_after_gap() {
        let (doc, slot, mut cand) = setup();
        cand.continuity = Some(ContinuityAnchor {
            gap_days: Some(70),
            anchor_load_kg: Some(140.0),
            anchor_e1rm_kg: Some(170.0),
        });
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert_eq!(adj.e1rm_kg, 170.0); // anchor cap binds below 200*0.90
        assert_eq!(adj.rir_add, 1);
    }

    #[test]
    fn unknown_inputs_are_neutral_limitations() {
        let (mut doc, slot, cand) = setup();
        doc.modifiers.readiness_step = None;
        doc.modifiers.deload = None;
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert_eq!(adj.e1rm_kg, 200.0);
        assert!(adj.limitations.iter().any(|l| l == "readiness_unknown"));
    }
}

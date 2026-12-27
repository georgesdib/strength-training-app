//! Clean load modifiers (P2, issue #80 option B).
//!
//! Principles per RESOLVER-ALGORITHM.md / AS-IMPLEMENTED.md. This
//! module owns the flare/continuity modifiers below. Readiness is
//! retired (DEC-READINESS-25) and has no core field; competition
//! taper only blocks top-set structure. The injury ceiling, per-lift
//! step and deload arithmetic are core-owned since schema v7
//! (issue #96 PR A) and live in `programme::reduce_slot`, applied
//! after this module so the deload compares against the cumulative
//! factor these modifiers produced.
//!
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

use crate::evaluator::EPSILON;
use crate::input::{
    Candidate, FlareReading, FlareSeverity, ModifierInputs, ModifierSettings, Role, SlotInput,
};
use crate::rir::WorkingRir;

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
    pub rir_floor: Option<WorkingRir>,
    /// Reasons in apply order, e.g. `flare_level_2:x0.900:rir>=3`.
    pub reasons: Vec<String>,
    /// Unknown-input limitations, `code` strings (slot added by caller).
    pub limitations: Vec<String>,
}

/// Continuity gap band, judged from the supplied day cut-points.
/// Typed so the band is matched, never string-compared; the label
/// exists only for the reason string.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum GapBand {
    Short,
    Medium,
    Long,
}

impl GapBand {
    fn as_str(self) -> &'static str {
        match self {
            Self::Short => "short",
            Self::Medium => "medium",
            Self::Long => "long",
        }
    }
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
    let mut rir_floor: Option<WorkingRir> = None;
    let mut reasons = Vec::new();
    let mut limitations = Vec::new();

    // Flare: full flare reduces main/spinal-loading lifts and floors RIR;
    // mild flare only floors main-lift RIR. Severity is the supplied
    // judged fact (schema v10); the recorded level is provenance for
    // the reason string and is never compared here.
    let spinal_loading = candidate.spinal_cost.is_some_and(|c| c > 0.0);
    match inputs.flare {
        Some(FlareReading {
            level,
            severity: FlareSeverity::Full,
        }) => {
            if slot.role == Role::Main || spinal_loading {
                factor *= settings.flare_load_multiplier;
                rir_floor = Some(settings.flare_rir_floor);
                reasons.push(format!(
                    "flare_level_{level}:x{:.3}:rir>={}",
                    settings.flare_load_multiplier, settings.flare_rir_floor
                ));
            }
        }
        Some(FlareReading {
            severity: FlareSeverity::Mild,
            ..
        }) => {
            if slot.role == Role::Main {
                rir_floor = Some(settings.mild_flare_rir_floor);
                reasons.push(format!("mild_flare:rir>={}", settings.mild_flare_rir_floor));
            }
        }
        Some(FlareReading {
            severity: FlareSeverity::None,
            ..
        }) => {}
        None => limitations.push("flare_unknown".to_string()),
    }

    // Continuity: anchor return-after-gap to last performance.
    let mut anchor_cap: Option<f64> = None;
    if let Some(anchor) = &candidate.continuity {
        if let Some(gap) = anchor.gap_days {
            let (mult, label) = if gap >= settings.continuity_long_gap_days {
                (settings.continuity_long_multiplier, GapBand::Long)
            } else if gap >= settings.continuity_medium_gap_days {
                (settings.continuity_medium_multiplier, GapBand::Medium)
            } else {
                (1.0, GapBand::Short)
            };
            if label != GapBand::Short {
                let label = label.as_str();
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
    if (clamped - factor).abs() > EPSILON {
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
pub fn effective_rir(scheme_rir: Option<WorkingRir>, adjusted: &Adjusted) -> Option<WorkingRir> {
    scheme_rir.map(|rir| {
        // Saturating: continuity headroom on an already-easy
        // scheme stays at the top of the working scale; it can
        // never raise a working target into a warm-up.
        let raised = rir.saturating_add(adjusted.rir_add);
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
    use crate::test_support::{candidate, input, rir, slot};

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
    fn flare_and_continuity_stack_but_clamp() {
        let (mut doc, slot, mut cand) = setup();
        cand.spinal_cost = Some(2.0);
        cand.continuity = Some(ContinuityAnchor {
            gap_days: Some(70),
            anchor_load_kg: Some(140.0),
            anchor_e1rm_kg: Some(400.0),
        });
        doc.modifiers.flare = Some(FlareReading {
            level: 3,
            severity: FlareSeverity::Full,
        });
        // Tighten the supplied bound so the clamp itself is exercised:
        // flare x0.90 and long-gap continuity x0.90 stack to x0.81.
        doc.settings.modifiers.min_factor = 0.85;
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert!((adj.factor - 0.85).abs() < 1e-9);
        assert_eq!(adj.rir_floor, Some(rir(3)));
        assert!(adj.reasons.iter().any(|r| r.starts_with("flare")));
        assert!(adj.reasons.iter().any(|r| r.starts_with("continuity")));
        assert!(adj.reasons.iter().any(|r| r.starts_with("factor_clamped")));
    }

    #[test]
    fn no_core_modifier_raises_load() {
        // Readiness is retired (DEC-READINESS-25) and taper has no
        // load multiplier: flare/continuity only ever reduce, and
        // the supplied max bound is 1.0.
        let (mut doc, slot, cand) = setup();
        doc.modifiers.flare = Some(FlareReading {
            level: 0,
            severity: FlareSeverity::None,
        });
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert_eq!(adj.factor, 1.0);
        assert_eq!(doc.settings.modifiers.max_factor, 1.0);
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
    fn effective_rir_saturates_at_the_working_scale_top() {
        // Continuity headroom on an already-easy scheme stays a
        // working target at RIR 5; it never becomes a warm-up.
        let (doc, slot, mut cand) = setup();
        cand.continuity = Some(ContinuityAnchor {
            gap_days: Some(70),
            anchor_load_kg: Some(140.0),
            anchor_e1rm_kg: Some(400.0),
        });
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert_eq!(adj.rir_add, 1);
        assert_eq!(effective_rir(Some(rir(5)), &adj), Some(WorkingRir::MAX));
        assert_eq!(effective_rir(Some(rir(4)), &adj), Some(rir(5)));
        assert_eq!(effective_rir(None, &adj), None);
    }

    #[test]
    fn unknown_inputs_are_neutral_limitations() {
        let (mut doc, slot, cand) = setup();
        doc.modifiers.flare = None;
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert_eq!(adj.e1rm_kg, 200.0);
        assert!(adj.limitations.iter().any(|l| l == "flare_unknown"));
    }
}

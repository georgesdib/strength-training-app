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
//!   a short gap adds RIR only (fixed factor is the identity; a
//!   calibrated short factor may still reduce), medium/long gaps
//!   scale down, add RIR, and may not exceed the anchor e1RM by more
//!   than the supplied excess. The factor is the calibrated band
//!   factor when the supplied calibration applied one (schema v14,
//!   judged adapter-side from completed returns), else the fixed
//!   YAML multiplier — calibration replaces or relaxes the fixed
//!   reduction only on the evidence the fact states, never silently.
//! * Whatever stacks, the combined factor is clamped to supplied bounds,
//!   so no combination of signals can produce an absurd load.
//!
//! Unknown inputs are neutral and named as limitations; they are never
//! read as favourable. Every applied rule leaves a reason string.

use crate::evaluator::EPSILON;
use crate::input::{
    Candidate, ContinuityBand, ContinuityBandStatus, FlareReading, FlareSeverity, ModifierInputs,
    ModifierSettings, Role, SlotInput,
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

/// One candidate's return-after-gap decision: band, factor and RIR
/// headroom, judged from the candidate's gap fact, the supplied
/// cut-points/fixed multipliers and the calibrated band fact.
/// Computed once per winner and shared by the e1RM adjustment here
/// and the set/RIR/supplied-load arithmetic in
/// `programme::reduce_slot`, so a bodyweight or adapter-supplied
/// item gets exactly the continuity its e1RM-solved twin would.
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ContinuityDecision {
    /// Gap band the candidate's gap falls in.
    pub band: ContinuityBand,
    /// Days since this exercise was last performed.
    pub gap_days: u32,
    /// Load factor applied: calibrated when the band estimate
    /// applied one, else the fixed multiplier (identity short).
    pub factor: f64,
    /// Fixed multiplier the calibrated factor replaced, or stands.
    pub fixed_factor: f64,
    /// The factor came from calibration, not the fixed rule.
    pub calibrated: bool,
    /// Returns the calibrated factor rests on (0 when fixed).
    pub calibrated_n: u32,
    /// RIR headroom the return adds (all bands, short included).
    pub rir_add: u32,
    /// Anchor e1RM cap, medium/long only: a short return is
    /// RIR-only by definition, so its load is not anchor-capped.
    pub anchor_cap_kg: Option<f64>,
}

impl ContinuityDecision {
    /// Reason string in the modifier-reasons vocabulary.
    #[must_use]
    pub fn reason(&self) -> String {
        let calibrated = if self.calibrated {
            format!(":calibrated_n{}", self.calibrated_n)
        } else {
            String::new()
        };
        format!(
            "continuity_{}_gap_{}d:x{:.3}:rir+{}{}",
            self.band.as_str(),
            self.gap_days,
            self.factor,
            self.rir_add,
            calibrated
        )
    }
}

/// Fixed multiplier for a band. Short is the identity by
/// definition (RIR-only band, DEC-CONTINUITY-01): 1.0 is not a
/// tunable reduction, it is the absence of one, so no YAML key
/// carries it. Medium/long are supplied YAML policy.
#[must_use]
pub fn fixed_factor(band: ContinuityBand, settings: &ModifierSettings) -> f64 {
    match band {
        ContinuityBand::Short => 1.0,
        ContinuityBand::Medium => settings.continuity_medium_multiplier,
        ContinuityBand::Long => settings.continuity_long_multiplier,
    }
}

/// Band for a gap under the supplied cut-points, or `None` below
/// the short cut-point (no continuity at all).
#[must_use]
pub fn gap_band(gap_days: u32, settings: &ModifierSettings) -> Option<ContinuityBand> {
    if gap_days >= settings.continuity_long_gap_days {
        Some(ContinuityBand::Long)
    } else if gap_days >= settings.continuity_medium_gap_days {
        Some(ContinuityBand::Medium)
    } else if gap_days >= settings.continuity_short_gap_days {
        Some(ContinuityBand::Short)
    } else {
        None
    }
}

/// The continuity decision for one candidate, or `None` when the
/// gap is unknown or below the short cut-point. Unknown is
/// neutral, never a fresh-start guess.
#[must_use]
pub fn continuity_decision(
    candidate: &Candidate,
    inputs: &ModifierInputs,
    settings: &ModifierSettings,
) -> Option<ContinuityDecision> {
    let anchor = candidate.continuity.as_ref()?;
    let gap_days = anchor.gap_days?;
    let band = gap_band(gap_days, settings)?;
    let fixed = fixed_factor(band, settings);
    let estimate = inputs.continuity_calibration.bands.get(band);
    let (factor, calibrated, calibrated_n) = match (estimate.status, estimate.factor) {
        (ContinuityBandStatus::Applied, Some(calibrated_factor)) => {
            (calibrated_factor, true, estimate.n)
        }
        // Validation rejects Applied-without-factor and
        // factor-without-Applied; anything else keeps fixed.
        _ => (fixed, false, 0),
    };
    let anchor_cap_kg = match band {
        ContinuityBand::Short => None,
        ContinuityBand::Medium | ContinuityBand::Long => anchor
            .anchor_e1rm_kg
            .map(|anchor_e1rm| anchor_e1rm * (1.0 + settings.continuity_anchor_max_excess)),
    };
    Some(ContinuityDecision {
        band,
        gap_days,
        factor,
        fixed_factor: fixed,
        calibrated,
        calibrated_n,
        rir_add: settings.continuity_rir_bump,
        anchor_cap_kg,
    })
}

/// Adjust `raw_e1rm_kg` for the winning candidate of `slot`.
///
/// Computed once for the winning assignment only — never inside search
/// evaluation (benchmark constraint, issue #80).
#[must_use]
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
    // Short gaps add RIR only unless calibration applied a factor;
    // the reason is stated either way, so a short return is never
    // a silent RIR change.
    let decision = continuity_decision(candidate, inputs, settings);
    if let Some(decision) = decision {
        factor *= decision.factor;
        rir_add += decision.rir_add;
        reasons.push(decision.reason());
    }

    // Combined bound: stacking can never produce an absurd load.
    let clamped = factor.clamp(settings.min_factor, settings.max_factor);
    if (clamped - factor).abs() > EPSILON {
        reasons.push(format!("factor_clamped:{factor:.3}->{clamped:.3}"));
        factor = clamped;
    }

    let mut e1rm_kg = raw_e1rm_kg * factor;
    if let Some(cap) = decision.and_then(|d| d.anchor_cap_kg) {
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

    fn with_gap(cand: &mut Candidate, gap_days: u32, anchor_e1rm_kg: f64) {
        cand.continuity = Some(ContinuityAnchor {
            gap_days: Some(gap_days),
            anchor_load_kg: Some(140.0),
            anchor_e1rm_kg: Some(anchor_e1rm_kg),
        });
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
        with_gap(&mut cand, 70, 400.0);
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
        with_gap(&mut cand, 70, 170.0);
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert_eq!(adj.e1rm_kg, 170.0); // anchor cap binds below 200*0.90
        assert_eq!(adj.rir_add, 1);
    }

    #[test]
    fn short_gap_is_rir_only_and_stated() {
        // 14-27 days: fixed factor is the identity, the RIR bump
        // still applies, and no anchor cap binds a short return.
        let (doc, slot, mut cand) = setup();
        with_gap(&mut cand, 14, 150.0);
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert_eq!(adj.e1rm_kg, 200.0);
        assert_eq!(adj.factor, 1.0);
        assert_eq!(adj.rir_add, 1);
        assert_eq!(
            adj.reasons,
            vec!["continuity_short_gap_14d:x1.000:rir+1".to_string()]
        );
        // Below the short cut-point there is no continuity at all.
        with_gap(&mut cand, 13, 150.0);
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert_eq!(adj.rir_add, 0);
        assert!(adj.reasons.is_empty());
    }

    #[test]
    fn calibrated_factor_replaces_or_relaxes_fixed() {
        // Applied medium estimate x0.98 relaxes the fixed x0.95;
        // the reason names the evidence count.
        let (mut doc, slot, mut cand) = setup();
        with_gap(&mut cand, 40, 400.0);
        let estimate = &mut doc.modifiers.continuity_calibration.bands.medium;
        estimate.status = ContinuityBandStatus::Applied;
        estimate.factor = Some(0.98);
        estimate.n = 12;
        estimate.median = Some(0.98);
        estimate.ci_low = Some(0.94);
        estimate.ci_high = Some(1.0);
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert!((adj.e1rm_kg - 196.0).abs() < 1e-9);
        assert_eq!(adj.rir_add, 1);
        assert_eq!(
            adj.reasons,
            vec!["continuity_medium_gap_40d:x0.980:rir+1:calibrated_n12".to_string()]
        );
    }

    #[test]
    fn calibrated_short_factor_may_reduce() {
        // Short fixed is RIR-only, but a well-observed short band
        // whose returns retained 0.97 applies that factor.
        let (mut doc, slot, mut cand) = setup();
        with_gap(&mut cand, 20, 400.0);
        let estimate = &mut doc.modifiers.continuity_calibration.bands.short;
        estimate.status = ContinuityBandStatus::Applied;
        estimate.factor = Some(0.97);
        estimate.n = 9;
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert!((adj.e1rm_kg - 194.0).abs() < 1e-9);
        assert_eq!(adj.rir_add, 1);
    }

    #[test]
    fn under_powered_band_keeps_fixed() {
        // Insufficient/uncertain/report-only estimates carry no
        // factor; the fixed multiplier stands, unstated as calibrated.
        let (mut doc, slot, mut cand) = setup();
        with_gap(&mut cand, 40, 400.0);
        doc.modifiers.continuity_calibration.bands.medium.status = ContinuityBandStatus::Uncertain;
        doc.modifiers.continuity_calibration.bands.medium.n = 6;
        let adj = adjust(200.0, &slot, &cand, &doc.modifiers, &doc.settings.modifiers);
        assert!((adj.e1rm_kg - 190.0).abs() < 1e-9);
        assert_eq!(
            adj.reasons,
            vec!["continuity_medium_gap_40d:x0.950:rir+1".to_string()]
        );
    }

    #[test]
    fn effective_rir_saturates_at_the_working_scale_top() {
        // Continuity headroom on an already-easy scheme stays a
        // working target at RIR 5; it never becomes a warm-up.
        let (doc, slot, mut cand) = setup();
        with_gap(&mut cand, 70, 400.0);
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

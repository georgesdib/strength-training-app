//! Warm-up ramps (P2): supplied percents/reps of the heaviest planned
//! group load, rounded down, plus an empty-bar rung when it sits below
//! the first rung and below the working load. Warm-ups are not working
//! volume (DEC-RIR-05). Each rung states its kind as
//! `Rir::WarmUp` (wire `"warm_up"`, schema v11); the stored RIR 6
//! sentinel (DEC-RIR-01) is stamped by the adapter at the storage
//! boundary only and never appears in the resolver documents.

use crate::input::{Candidate, SlotInput, WarmupSettings};
use crate::loads::{round_down, UNKNOWN_INCREMENT_KG};
use crate::output::WarmupSet;
use crate::rir::Rir;

/// Build the ramp for one winning slot. Empty when disabled, when
/// restricted to essential slots and this slot is not, or without a load.
#[must_use]
pub fn ramp(
    slot: &SlotInput,
    candidate: &Candidate,
    heaviest_load_kg: Option<f64>,
    settings: &WarmupSettings,
) -> Vec<WarmupSet> {
    ramp_for(
        slot.essential,
        candidate.load_increment_kg,
        heaviest_load_kg,
        settings,
    )
}

/// [`ramp`] from the two item facts it reads, for an edited plan item.
#[must_use]
pub fn ramp_for(
    essential: bool,
    load_increment_kg: Option<f64>,
    heaviest_load_kg: Option<f64>,
    settings: &WarmupSettings,
) -> Vec<WarmupSet> {
    if !settings.enabled || (settings.apply_to_essential && !essential) {
        return Vec::new();
    }
    let Some(working) = heaviest_load_kg.filter(|l| *l > 0.0) else {
        return Vec::new();
    };
    let inc = load_increment_kg
        .filter(|i| *i > 0.0)
        .unwrap_or(UNKNOWN_INCREMENT_KG);
    let mut rungs: Vec<WarmupSet> = settings
        .percents
        .iter()
        .zip(&settings.reps)
        .filter_map(|(pct, reps)| {
            let load = round_down(working * pct, inc);
            (load > 0.0 && load < working).then_some(WarmupSet {
                load_kg: Some(load),
                reps: *reps,
                rir: Rir::WarmUp,
            })
        })
        .collect();
    rungs.sort_by(|a, b| {
        a.load_kg
            .partial_cmp(&b.load_kg)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    rungs.dedup_by(|a, b| a.load_kg == b.load_kg);
    if settings.bar_kg > 0.0
        && settings.bar_kg < working
        && rungs
            .first()
            .is_none_or(|r| settings.bar_kg < r.load_kg.unwrap_or(f64::MAX))
    {
        rungs.insert(
            0,
            WarmupSet {
                load_kg: Some(settings.bar_kg),
                reps: settings.bar_reps,
                rir: Rir::WarmUp,
            },
        );
    }
    rungs
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::Role;
    use crate::test_support::{candidate, input, slot};

    #[test]
    fn ramp_ascending_with_bar() {
        let doc = input();
        let s = slot("main", Role::Main, true, vec![candidate("a", "squat")]);
        let c = candidate("a", "squat");
        let rungs = ramp(&s, &c, Some(160.0), &doc.settings.warmup);
        let loads: Vec<f64> = rungs.iter().filter_map(|r| r.load_kg).collect();
        assert_eq!(loads, vec![20.0, 80.0, 110.0, 135.0]);
        assert!(loads.windows(2).all(|w| w[0] < w[1]));
    }

    #[test]
    fn no_load_no_ramp_and_essential_gate() {
        let doc = input();
        let s = slot("acc", Role::Accessory, false, vec![candidate("x", "core")]);
        let c = candidate("x", "core");
        assert!(ramp(&s, &c, Some(100.0), &doc.settings.warmup).is_empty());
        let main = slot("main", Role::Main, true, vec![candidate("a", "squat")]);
        assert!(ramp(&main, &c, None, &doc.settings.warmup).is_empty());
    }
}

//! Session time estimate (P2): supplied constants only.
//! `sum(sets * (set_seconds + rest)) + warmup_sets * warmup_set_seconds`,
//! in minutes. A planning estimate, not a measured duration.

use crate::input::{SlotInput, TimeSettings};

/// Estimate minutes for the emitted slots (with their effective
/// set counts, under-MEV additions included) and warm-up counts.
#[must_use]
pub fn estimate_minutes(emitted: &[(&SlotInput, u32, usize)], settings: &TimeSettings) -> f64 {
    let seconds: f64 = emitted
        .iter()
        .map(|(slot, sets, warmups)| {
            let rest = f64::from(slot.scheme.rest_seconds.unwrap_or(0));
            f64::from(*sets) * (settings.set_seconds + rest)
                + f64::from(u32::try_from(*warmups).unwrap_or(u32::MAX))
                    * settings.warmup_set_seconds
        })
        .sum();
    seconds / 60.0
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::Role;
    use crate::test_support::{candidate, input, slot};

    #[test]
    fn estimate_uses_supplied_constants() {
        let doc = input();
        let s = slot("main", Role::Main, true, vec![candidate("a", "squat")]);
        // 3 sets * (30 + 120) + 4 warmups * 30 = 570s = 9.5 min
        assert_eq!(estimate_minutes(&[(&s, 3, 4)], &doc.settings.time), 9.5);
    }
}

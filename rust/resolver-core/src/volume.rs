//! Weekly volume ledger (P2): per-group done + session vs target/band,
//! with deficit/surplus. Band arithmetic matches the P1 band gate:
//! per-group half-width `max(band_min, tolerance * target)`. The
//! resolver never widens the band to manufacture a winner.
//! Minimum-session shaping is deferred (owner decision).

use std::collections::BTreeMap;

use crate::evaluator;
use crate::input::ResolverInput;
use crate::output::{BandPosition, VolumeLedgerEntry};

/// Ledger from the winning evaluation's per-group session sets.
#[must_use]
pub fn ledger(
    input: &ResolverInput,
    session_sets: &BTreeMap<String, f64>,
) -> Vec<VolumeLedgerEntry> {
    input
        .constraints
        .volume
        .groups
        .iter()
        .map(|group| {
            let session = session_sets.get(&group.group).copied().unwrap_or(0.0);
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
                deficit_sets: (group.target_sets - after).max(0.0),
                surplus_sets: (after - group.target_sets).max(0.0),
            }
        })
        .collect()
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::test_support::input;

    #[test]
    fn deficit_surplus_and_position() {
        let doc = input();
        let entries = ledger(&doc, &BTreeMap::from([("squat".to_string(), 3.0)]));
        assert_eq!(entries[0].after_sets, 6.0);
        assert_eq!(entries[0].position, BandPosition::Within);
        assert_eq!(entries[0].deficit_sets, 0.0);
        let entries = ledger(&doc, &BTreeMap::new());
        assert_eq!(entries[0].position, BandPosition::Under);
        assert_eq!(entries[0].deficit_sets, 3.0);
    }
}

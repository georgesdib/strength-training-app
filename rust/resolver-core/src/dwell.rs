//! Dwell: repetition/variation ordering of each eligible pool.
//!
//! Dwell owns repetition and variation; nothing downstream re-scores
//! dwell counts or last choice. The Python mechanism (bounded factor
//! sort + deterministic SHA draw + demote-last-choice) collapses here
//! into one seeded weighted draw, per the issue #80 redesign:
//!
//! 1. **Cap.** Candidates at or above `settings.dwell.target` rotate
//!    out (`dwell_cap` exclusion). If *every* eligible candidate is at
//!    the cap, the pool is kept whole, `all_at_cap` is set and the
//!    caller warns — an empty pool would be a worse failure than
//!    repeating a lift.
//! 2. **Weighted ordering within pattern class.** Pattern classes keep
//!    first-appearance (catalogue) order and the draw never moves a
//!    candidate across a class, so dwell cannot override structure or
//!    coverage. Within a class, candidates are sampled without
//!    replacement with weight `floor + f(count)`, where
//!    `f(c) = 1 - exp(-c / tau)` is the bounded dwell factor (an
//!    incumbent in its cycle is sticky; a never-done lift is
//!    unattractive but reachable through the exploration floor).
//! 3. **Last choice folded into the weighting.** The slot's last
//!    choice (most recent `last_choice_date` among eligible
//!    candidates, else the previous choice when it is in the pool) has
//!    its weight multiplied by `1 - probability`, replacing Python's
//!    occasional demotion-to-end with a continuous fold. It is
//!    retained as a fallback, never removed by the fold.
//!
//! Sampling uses Efraimidis–Spirakis keys (`u^(1/weight)`, higher
//! first), so the whole ordering — weights, keys, ranks — is recorded
//! in diagnostics and reconstructible. Non-determinism is acceptable
//! (owner decision): with no pinned seed the base seed is drawn freely
//! and *reported* in diagnostics, so any ordering can be reproduced
//! after the fact by pinning `settings.dwell.seed` to it. With a
//! pinned seed the ordering is exactly reproducible, which is what
//! tests rely on.

use std::collections::hash_map::RandomState;
use std::hash::{BuildHasher, Hasher};

use crate::input::{DwellSettings, SlotInput};
use crate::output::{DwellEntry, DwellOrdering, Exclusion, ExclusionReason, Warning};

/// One slot's dwell outcome: ordered candidate indices plus diagnostics.
#[derive(Debug, Clone, PartialEq)]
pub struct SlotDwell {
    /// Candidate indices in dwell order (rank 0 first).
    pub ordered: Vec<usize>,
    /// Diagnostics entry for this slot.
    pub ordering: DwellOrdering,
    /// `dwell_cap` exclusions, catalogue order.
    pub exclusions: Vec<Exclusion>,
    /// `dwell_all_at_cap` warning when the pool was kept whole.
    pub warning: Option<Warning>,
}

/// The bounded dwell factor `1 - exp(-count / tau)`, in `[0, 1)`.
/// A non-positive `tau` saturates immediately for any done candidate,
/// matching the Python factor.
#[must_use]
pub fn factor(count: u32, tau: f64) -> f64 {
    if count == 0 {
        return 0.0;
    }
    if tau <= 0.0 {
        return 1.0;
    }
    (1.0 - (-f64::from(count) / tau).exp()).clamp(0.0, 1.0)
}

/// `SplitMix64`: a tiny deterministic generator, enough for a weighted
/// draw and free of external dependencies (the core stays serde-only).
#[derive(Debug, Clone)]
pub struct Rng(u64);

impl Rng {
    #[must_use]
    pub fn new(seed: u64) -> Self {
        Self(seed)
    }

    fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    /// Uniform in `(0, 1]`: never zero, so `u^(1/weight)` is finite.
    fn next_unit(&mut self) -> f64 {
        // 53 random bits, shifted so the value is in (0, 1].
        let bits = self.next_u64() >> 11;
        #[allow(clippy::cast_precision_loss)]
        let unit = (bits + 1) as f64 / (1_u64 << 53) as f64;
        unit.min(1.0)
    }
}

/// Mix a base seed with a slot id, so each slot draws independently
/// while the whole document stays reproducible from the base seed.
fn slot_seed(base_seed: u64, slot_id: &str) -> u64 {
    // FNV-1a over the slot id, then a SplitMix64 finaliser.
    let mut hash = 0xcbf2_9ce4_8422_2325_u64 ^ base_seed;
    for byte in slot_id.bytes() {
        hash ^= u64::from(byte);
        hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
    }
    let mut rng = Rng::new(hash);
    rng.next_u64()
}

/// A free base seed for unpinned draws. `RandomState` keys are
/// process-random, which is exactly the sanctioned non-determinism:
/// no clock, no I/O, and the seed used is reported in diagnostics.
#[must_use]
pub fn free_seed() -> u64 {
    let mut hasher = RandomState::new().build_hasher();
    hasher.write_u64(0x80);
    hasher.finish()
}

/// The slot's last choice among `eligible`: most recent
/// `last_choice_date` (ISO dates order lexicographically; ties keep
/// catalogue order), else the previous choice if it is in the pool.
fn last_choice(slot: &SlotInput, eligible: &[usize]) -> Option<usize> {
    let dated = eligible
        .iter()
        .copied()
        .filter(|&index| slot.candidates[index].last_choice_date.is_some())
        .max_by(|&a, &b| {
            slot.candidates[a]
                .last_choice_date
                .cmp(&slot.candidates[b].last_choice_date)
                // max_by returns the last maximum; invert the index
                // comparison so ties keep the catalogue-earliest.
                .then(b.cmp(&a))
        });
    dated.or_else(|| {
        let previous = slot.previous_choice.as_ref()?;
        eligible
            .iter()
            .copied()
            .find(|&index| slot.candidates[index].exercise_id == previous.exercise_id)
    })
}

/// Apply the dwell cap: rotate out at/above target, unless every
/// eligible candidate is at cap, in which case keep the pool whole.
fn cap_pool(
    slot: &SlotInput,
    eligible: &[usize],
    target: u32,
) -> (Vec<usize>, Vec<Exclusion>, Option<Warning>, bool) {
    let under_cap: Vec<usize> = eligible
        .iter()
        .copied()
        .filter(|&index| slot.candidates[index].dwell_count < target)
        .collect();
    let all_at_cap = !eligible.is_empty() && under_cap.is_empty();
    let (pool, exclusions, warning) = if all_at_cap {
        (
            eligible.to_vec(),
            Vec::new(),
            Some(Warning {
                code: "dwell_all_at_cap".to_string(),
                message: format!(
                    "every eligible candidate for slot {} is at the dwell cap ({target}); pool kept whole",
                    slot.id
                ),
                slot_id: Some(slot.id.clone()),
            }),
        )
    } else {
        let exclusions = eligible
            .iter()
            .copied()
            .filter(|index| !under_cap.contains(index))
            .map(|index| Exclusion {
                slot_id: slot.id.clone(),
                exercise_id: slot.candidates[index].exercise_id.clone(),
                reason: ExclusionReason::DwellCap,
                detail: Some(format!(
                    "dwell count {} at or above target {target}",
                    slot.candidates[index].dwell_count
                )),
            })
            .collect();
        (under_cap, exclusions, None)
    };

    (pool, exclusions, warning, all_at_cap)
}

/// Apply the dwell cap and weighted ordering to one slot's eligible pool.
#[must_use]
pub fn order_slot(
    slot: &SlotInput,
    eligible: &[usize],
    settings: &DwellSettings,
    base_seed: u64,
) -> SlotDwell {
    let (pool, exclusions, warning, all_at_cap) = cap_pool(slot, eligible, settings.target);
    let last = last_choice(slot, &pool);
    let probability = settings.probability.clamp(0.0, 1.0);
    let mut rng = Rng::new(slot_seed(base_seed, &slot.id));

    // Draw one key per pool candidate in catalogue order, so the draw
    // sequence does not depend on class grouping.
    let mut keyed: Vec<(usize, f64, f64)> = pool
        .iter()
        .map(|&index| {
            let candidate = &slot.candidates[index];
            let mut weight =
                settings.exploration_floor + factor(candidate.dwell_count, settings.tau);
            if Some(index) == last {
                weight *= 1.0 - probability;
            }
            let key = if weight > 0.0 {
                rng.next_unit().powf(1.0 / weight)
            } else {
                // Probability 1 folds the last choice to weight 0: it
                // ranks last in its class but is retained.
                let _ = rng.next_unit();
                0.0
            };
            (index, weight, key)
        })
        .collect();

    // Pattern classes in first-appearance order; sort only within one.
    let mut class_order: Vec<Option<String>> = Vec::new();
    for &index in &pool {
        let pattern = slot.candidates[index].pattern.clone();
        if !class_order.contains(&pattern) {
            class_order.push(pattern);
        }
    }
    let mut ordered: Vec<(usize, f64, f64)> = Vec::with_capacity(keyed.len());
    for pattern in &class_order {
        let mut class: Vec<(usize, f64, f64)> = keyed
            .iter()
            .copied()
            .filter(|(index, _, _)| &slot.candidates[*index].pattern == pattern)
            .collect();
        class.sort_by(|a, b| {
            b.2.partial_cmp(&a.2)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then(a.0.cmp(&b.0))
        });
        ordered.extend(class);
    }
    keyed.clear();

    let entries: Vec<DwellEntry> = ordered
        .iter()
        .enumerate()
        .map(|(rank, &(index, weight, key))| {
            let candidate = &slot.candidates[index];
            DwellEntry {
                exercise_id: candidate.exercise_id.clone(),
                pattern: candidate.pattern.clone(),
                dwell_count: candidate.dwell_count,
                weight,
                draw_key: key,
                last_choice: Some(index) == last,
                #[allow(clippy::cast_possible_truncation)]
                rank: rank as u32,
            }
        })
        .collect();

    SlotDwell {
        ordered: ordered.iter().map(|(index, _, _)| *index).collect(),
        ordering: DwellOrdering {
            slot_id: slot.id.clone(),
            entries,
            seed_used: Some(base_seed),
            all_at_cap,
        },
        exclusions,
        warning,
    }
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{PreviousChoice, Role};
    use crate::test_support::{candidate, input, slot};

    fn settings() -> DwellSettings {
        input().settings.dwell
    }

    #[test]
    fn cap_excludes_at_target_and_keeps_pool_when_all_at_cap() {
        let mut at_cap = candidate("at_cap", "squat");
        at_cap.dwell_count = 7;
        let mut under = candidate("under", "squat");
        under.dwell_count = 6;
        let s = slot("main", Role::Main, true, vec![at_cap.clone(), under]);
        let result = order_slot(&s, &[0, 1], &settings(), 42);
        assert_eq!(result.ordered, vec![1]);
        assert_eq!(result.exclusions.len(), 1);
        assert_eq!(result.exclusions[0].reason, ExclusionReason::DwellCap);
        assert!(!result.ordering.all_at_cap);
        assert!(result.warning.is_none());

        let mut also_at_cap = candidate("also", "squat");
        also_at_cap.dwell_count = 9;
        let s = slot("main", Role::Main, true, vec![at_cap, also_at_cap]);
        let result = order_slot(&s, &[0, 1], &settings(), 42);
        assert_eq!(result.ordered.len(), 2, "pool kept whole");
        assert!(result.ordering.all_at_cap);
        assert!(result.exclusions.is_empty());
        assert_eq!(result.warning.unwrap().code, "dwell_all_at_cap");
    }

    #[test]
    fn supplied_exploration_floor_sets_zero_dwell_weight() {
        let mut fresh = candidate("fresh", "squat");
        fresh.dwell_count = 0;
        let s = slot("main", Role::Main, true, vec![fresh]);
        let mut cfg = settings();
        cfg.exploration_floor = 0.25;
        cfg.probability = 0.0;
        let result = order_slot(&s, &[0], &cfg, 42);
        assert!((result.ordering.entries[0].weight - 0.25).abs() < 1e-12);
    }

    #[test]
    fn ordering_never_crosses_pattern_class() {
        // Hinge candidates have huge dwell; squat class still first
        // because it appears first in the catalogue.
        let mut squat = candidate("squat_a", "squat");
        squat.dwell_count = 0;
        let mut hinge = candidate("hinge_a", "hinge");
        hinge.dwell_count = 6;
        let mut squat_b = candidate("squat_b", "squat");
        squat_b.dwell_count = 0;
        let s = slot("acc", Role::Accessory, false, vec![squat, hinge, squat_b]);
        for seed in 0..50 {
            let result = order_slot(&s, &[0, 1, 2], &settings(), seed);
            let patterns: Vec<_> = result
                .ordering
                .entries
                .iter()
                .map(|e| e.pattern.as_deref())
                .collect();
            assert_eq!(patterns, vec![Some("squat"), Some("squat"), Some("hinge")]);
        }
    }

    #[test]
    fn seeded_draw_is_reproducible_and_weighted_by_dwell() {
        let mut incumbent = candidate("incumbent", "squat");
        incumbent.dwell_count = 6;
        let mut fresh = candidate("fresh", "squat");
        fresh.dwell_count = 0;
        let s = slot("main", Role::Main, true, vec![fresh, incumbent]);
        let first = order_slot(&s, &[0, 1], &settings(), 42);
        let second = order_slot(&s, &[0, 1], &settings(), 42);
        assert_eq!(first, second);
        // The incumbent's weight dwarfs the fresh lift's, so it ranks
        // first for the overwhelming majority of seeds.
        let wins = (0..200)
            .filter(|seed| order_slot(&s, &[0, 1], &settings(), *seed).ordered[0] == 1)
            .count();
        assert!(wins > 150, "incumbent won {wins}/200");
        let entry = &first.ordering.entries[0];
        assert_eq!(entry.rank, 0);
        assert_eq!(first.ordering.seed_used, Some(42));
    }

    #[test]
    fn last_choice_weight_is_folded_not_removed() {
        let mut last = candidate("last", "squat");
        last.dwell_count = 3;
        last.last_choice_date = Some("2026-12-28".to_string());
        let mut other = candidate("other", "squat");
        other.dwell_count = 3;
        other.last_choice_date = Some("2026-12-01".to_string());
        let s = slot("main", Role::Main, true, vec![last, other]);
        let mut cfg = settings();
        cfg.probability = 0.5;
        let result = order_slot(&s, &[0, 1], &cfg, 42);
        let last_entry = result
            .ordering
            .entries
            .iter()
            .find(|e| e.exercise_id == "last")
            .unwrap();
        let other_entry = result
            .ordering
            .entries
            .iter()
            .find(|e| e.exercise_id == "other")
            .unwrap();
        assert!(last_entry.last_choice);
        assert!(!other_entry.last_choice);
        assert!((last_entry.weight * 2.0 - other_entry.weight).abs() < 1e-12);
        assert_eq!(result.ordered.len(), 2, "folded, not removed");

        // Previous choice is the fallback last choice when undated.
        let mut s = slot(
            "main",
            Role::Main,
            true,
            vec![candidate("prev", "squat"), candidate("next", "squat")],
        );
        s.previous_choice = Some(PreviousChoice {
            exercise_id: "prev".to_string(),
            pattern: Some("squat".to_string()),
            family: None,
            lift_group_family: None,
            volume_target_key: Some("squat".to_string()),
            primary_muscles: Vec::new(),
        });
        let result = order_slot(&s, &[0, 1], &settings(), 42);
        assert!(
            result
                .ordering
                .entries
                .iter()
                .find(|e| e.exercise_id == "prev")
                .unwrap()
                .last_choice
        );
    }

    #[test]
    fn factor_matches_bounded_shape() {
        assert_eq!(factor(0, 0.5), 0.0);
        assert!(factor(1, 0.5) > 0.86 && factor(1, 0.5) < 0.87);
        assert!(factor(6, 0.5) > 0.999);
        assert_eq!(factor(1, 0.0), 1.0);
    }
}

//! Dwell: repetition/variation ordering of each eligible pool.
//!
//! Dwell owns repetition and variation; nothing downstream re-scores
//! dwell counts or last choice. Per
//! `docs/technical/methodology/RESOLVER-ALGORITHM.md` and
//! `DWELL-AND-ROTATION.md`, ordering is algorithm-owned and seeded
//! (issue #113 stage 3):
//!
//! 1. **Cap.** Candidates at or above `settings.dwell.target` rotate
//!    out (`dwell_cap` exclusion). If *every* eligible candidate is at
//!    the cap, the pool is kept whole, `all_at_cap` is set and the
//!    caller warns — an empty pool would be a worse failure than
//!    repeating a lift.
//! 2. **Structural class, then weighted ordering within it.** Classes
//!    with a known-history candidate come first, then pattern name;
//!    the draw never moves a candidate across a class, so dwell cannot
//!    override structure or coverage. Within a class, known-history
//!    candidates precede never-done ones (a structural feasibility
//!    guard: a binding node budget must reach loadable, evaluable
//!    assignments before exploring unknown lifts), then candidates are
//!    sampled without replacement with weight `floor + f(count)`,
//!    where `f(c) = 1 - exp(-c / tau)` is the bounded dwell factor (an
//!    incumbent in its cycle is sticky; a never-done lift is
//!    unattractive but reachable through the exploration floor).
//! 3. **Last choice folded into the weighting.** The slot's last
//!    choice (most recent `last_choice_date` among eligible
//!    candidates, canonical-smallest id on a date tie, else the
//!    previous choice when it is in the pool) has its weight
//!    multiplied by `1 - probability`, a continuous fold rather than
//!    occasional demotion-to-end. It is retained as a fallback, never
//!    removed by the fold.
//!
//! Each candidate's draw is keyed only by (session seed, slot id,
//! exercise id): adding or removing a collection member never
//! reshuffles surviving candidates, and input pool order is
//! irrelevant. Canonical exercise id is only the final exact-tie
//! fallback. Sampling uses Efraimidis–Spirakis keys
//! (`u^(1/weight)`, higher first), so the whole ordering — weights,
//! keys, ranks — is recorded in diagnostics and reconstructible.
//! Non-determinism is acceptable (owner decision): with no pinned
//! seed the base seed is drawn freely and *reported* in diagnostics,
//! so any ordering can be reproduced after the fact by pinning
//! `settings.dwell.seed` to it. With a pinned seed the ordering is
//! exactly reproducible, which is what tests rely on. The hash
//! construction below is the shared seeded-ordering mechanism, stated
//! once here and once in `strength_coach/features/dwell.py`; it is
//! deliberately not supplied policy, because a configurable hash
//! would let config change arithmetic identity without changing any
//! policy value.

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
    /// `dwell_cap` exclusions, canonical exercise-id order.
    pub exclusions: Vec<Exclusion>,
    /// `dwell_all_at_cap` warning when the pool was kept whole.
    pub warning: Option<Warning>,
}

/// The bounded dwell factor `1 - exp(-count / tau)`, in `[0, 1)`.
/// A non-positive `tau` saturates immediately for any done candidate,
/// per the documented dwell factor.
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

/// FNV-1a over the framed parts, finished with the `SplitMix64`
/// finaliser. Framing is unambiguous: the domain tag, the seed as
/// eight little-endian bytes, then each part NUL-terminated, so no
/// two distinct (domain, seed, parts) tuples frame alike.
fn hash64(domain: &str, seed: u64, parts: &[&str]) -> u64 {
    let mut state = fnv_start(domain, seed);
    for part in parts {
        fnv_feed(&mut state, part.as_bytes());
        fnv_feed(&mut state, &[0]);
    }
    splitmix_finish(state)
}

fn fnv_start(domain: &str, seed: u64) -> u64 {
    let mut state = 0xcbf2_9ce4_8422_2325_u64;
    fnv_feed(&mut state, domain.as_bytes());
    fnv_feed(&mut state, &[0]);
    fnv_feed(&mut state, &seed.to_le_bytes());
    state
}

fn fnv_feed(state: &mut u64, bytes: &[u8]) {
    for &byte in bytes {
        *state ^= u64::from(byte);
        *state = state.wrapping_mul(0x0000_0100_0000_01b3);
    }
}

// SplitMix64 finaliser: avalanches the FNV state so nearby ids
// and seeds draw independently.
fn splitmix_finish(state: u64) -> u64 {
    let mut z = state.wrapping_add(0x9E37_79B9_7F4A_7C15);
    z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
    z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
    z ^ (z >> 31)
}

/// Candidate-stable seeded draw in `(0, 1]` for one candidate of one
/// unit, keyed only by (seed, unit id, exercise id).
#[must_use]
pub fn candidate_unit(seed: u64, unit_id: &str, exercise_id: &str) -> f64 {
    let bits = hash64("dwell-draw-v1", seed, &[unit_id, exercise_id]) >> 11;
    #[allow(clippy::cast_precision_loss)]
    let unit = (bits + 1) as f64 / (1_u64 << 53) as f64;
    unit.min(1.0)
}

/// Seeded tie-break key for one assignment: hash of the seed and the
/// canonical assignment signature (`slot=exercise` pairs sorted by
/// slot, then exercise). Smaller wins; canonical assignment order is
/// only the fallback after an exact hash tie.
#[must_use]
pub fn assignment_tie_key(seed: u64, assignment: &[(&str, &str)]) -> u64 {
    assignment_tie_key_iter(seed, assignment.iter().copied())
}

/// Iterator form of [`assignment_tie_key`], avoiding an intermediate
/// pair vector at the evaluator's hot leaf callsite.
#[must_use]
pub fn assignment_tie_key_iter<'a, I>(seed: u64, assignment: I) -> u64
where
    I: IntoIterator<Item = (&'a str, &'a str)>,
{
    let mut pairs: Vec<(&str, &str)> = assignment.into_iter().collect();
    pairs.sort_unstable();
    let mut state = fnv_start("assignment-tie-v1", seed);
    for (index, (slot, exercise)) in pairs.iter().enumerate() {
        if index > 0 {
            fnv_feed(&mut state, &[0x1f]);
        }
        fnv_feed(&mut state, slot.as_bytes());
        fnv_feed(&mut state, b"=");
        fnv_feed(&mut state, exercise.as_bytes());
    }
    fnv_feed(&mut state, &[0]);
    splitmix_finish(state)
}

/// A free base seed for unpinned draws. `RandomState` keys are
/// process-random, which is exactly the sanctioned non-determinism:
/// no clock, no I/O, and the seed used is reported in diagnostics.
/// Masked to the JSON-safe seed range every consumer round-trips.
#[must_use]
pub fn free_seed() -> u64 {
    let mut hasher = RandomState::new().build_hasher();
    hasher.write_u64(0x80);
    hasher.finish() & ((1_u64 << 53) - 1)
}

/// The slot's last choice among `eligible`: most recent
/// `last_choice_date` (ISO dates order lexicographically; a date tie
/// keeps the canonical-smallest exercise id), else the previous
/// choice if it is in the pool.
fn last_choice(slot: &SlotInput, eligible: &[usize]) -> Option<usize> {
    let dated = eligible
        .iter()
        .copied()
        .filter(|&index| slot.candidates[index].last_choice_date.is_some())
        .max_by(|&a, &b| {
            slot.candidates[a]
                .last_choice_date
                .cmp(&slot.candidates[b].last_choice_date)
                // max_by returns the last maximum; invert the id
                // comparison so a date tie keeps the smallest id.
                .then(
                    slot.candidates[b]
                        .exercise_id
                        .cmp(&slot.candidates[a].exercise_id),
                )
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
    let (pool, mut exclusions, warning) = if all_at_cap {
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
    exclusions.sort_by(|a, b| a.exercise_id.cmp(&b.exercise_id));

    (pool, exclusions, warning, all_at_cap)
}

/// Apply the dwell cap and seeded weighted ordering to one slot's
/// eligible pool. Input pool order is irrelevant.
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

    // One candidate-stable key per pool candidate.
    let keyed: Vec<(usize, f64, f64)> = pool
        .iter()
        .map(|&index| {
            let candidate = &slot.candidates[index];
            let mut weight =
                settings.exploration_floor + factor(candidate.dwell_count, settings.tau);
            if Some(index) == last {
                weight *= 1.0 - probability;
            }
            let key = if weight > 0.0 {
                candidate_unit(base_seed, &slot.id, &candidate.exercise_id).powf(1.0 / weight)
            } else {
                // Probability 1 folds the last choice to weight 0: it
                // ranks last in its class but is retained.
                0.0
            };
            (index, weight, key)
        })
        .collect();

    // Structural classes: known-history classes first, then pattern
    // name; sort only within one class.
    let mut class_order: Vec<Option<String>> = Vec::new();
    for &index in &pool {
        let pattern = slot.candidates[index].pattern.clone();
        if !class_order.contains(&pattern) {
            class_order.push(pattern);
        }
    }
    class_order.sort_by(|a, b| {
        let has_history = |pattern: &Option<String>| {
            pool.iter().any(|&index| {
                &slot.candidates[index].pattern == pattern
                    && slot.candidates[index].last_choice_date.is_some()
            })
        };
        has_history(b)
            .cmp(&has_history(a))
            .then_with(|| a.as_deref().unwrap_or("").cmp(b.as_deref().unwrap_or("")))
    });
    let mut ordered: Vec<(usize, f64, f64)> = Vec::with_capacity(keyed.len());
    for pattern in &class_order {
        let mut class: Vec<(usize, f64, f64)> = keyed
            .iter()
            .copied()
            .filter(|(index, _, _)| &slot.candidates[*index].pattern == pattern)
            .collect();
        class.sort_by(|a, b| {
            slot.candidates[b.0]
                .last_choice_date
                .is_some()
                .cmp(&slot.candidates[a.0].last_choice_date.is_some())
                .then_with(|| b.2.partial_cmp(&a.2).unwrap_or(std::cmp::Ordering::Equal))
                .then(
                    slot.candidates[a.0]
                        .exercise_id
                        .cmp(&slot.candidates[b.0].exercise_id),
                )
        });
        ordered.extend(class);
    }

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
        // Hinge candidates have huge dwell, but the draw never crosses
        // a structural class: with no known history either side,
        // classes order by pattern name (hinge before squat) whatever
        // the input pool order.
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
            assert_eq!(patterns, vec![Some("hinge"), Some("squat"), Some("squat")]);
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

    #[test]
    fn draw_is_candidate_stable_and_pool_order_independent() {
        let mut a = candidate("a_lift", "squat");
        a.dwell_count = 2;
        let mut b = candidate("b_lift", "squat");
        b.dwell_count = 1;
        let mut c = candidate("c_lift", "squat");
        c.dwell_count = 3;
        let s = slot("main", Role::Main, true, vec![a, b, c]);
        let keys = |result: &SlotDwell| {
            result
                .ordering
                .entries
                .iter()
                .map(|e| (e.exercise_id.clone(), e.draw_key))
                .collect::<Vec<_>>()
        };
        let full = order_slot(&s, &[0, 1, 2], &settings(), 42);
        let permuted = order_slot(&s, &[2, 0, 1], &settings(), 42);
        assert_eq!(keys(&full), keys(&permuted));
        // Removing b_lift must not reshuffle the survivors' keys or
        // their relative order.
        let reduced = order_slot(&s, &[2, 0], &settings(), 42);
        let survivors: Vec<_> = keys(&full)
            .into_iter()
            .filter(|(id, _)| id != "b_lift")
            .collect();
        assert_eq!(keys(&reduced), survivors);
    }

    #[test]
    fn hash_vectors_match_the_shared_construction() {
        let unit = candidate_unit(42, "squat_main", "ssb_squat");
        assert!((unit - 0.6988792696882836).abs() < 1e-15, "{unit}");
        assert_eq!(
            assignment_tie_key(42, &[("b", "y"), ("a", "x")]),
            379_076_026_991_564_259
        );
        // Signature is canonical: pair order does not matter.
        assert_eq!(
            assignment_tie_key(42, &[("a", "x"), ("b", "y")]),
            assignment_tie_key(42, &[("b", "y"), ("a", "x")])
        );
        assert_eq!(
            assignment_tie_key_iter(42, [("b", "y"), ("a", "x")].into_iter()),
            379_076_026_991_564_259
        );
    }
}

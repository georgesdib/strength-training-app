//! Hard eligibility: which pool candidates may fill a slot at all.
//!
//! Eligibility is pass/fail and runs before dwell, search and every soft
//! comparison. The core sees only assignable candidates after this
//! layer: suggestion-only candidates (unrated under a confirm policy,
//! `will_do`/`feels_bad` preference blocks) are excluded here with a
//! named reason, because preview/suggestion filtering is adapter work
//! and an automatic assignment must never quietly contain one.
//!
//! Precedence is fixed and stable (documented eligibility order in
//! `RUST-RESOLVER-AS-IMPLEMENTED.md`): pattern disabled, pattern not permitted,
//! constraint veto, injury exclusion, then suitability
//! (unrated, cannot-do, will-do, feels-bad). The first matching reason
//! is the recorded reason, so a candidate excluded for two reasons is
//! reported once, deterministically. Exclusions are emitted in slot
//! template order, then pool catalogue order.

use crate::input::{Candidate, EligibilitySettings, SlotInput, UnratedMode};
use crate::output::{Exclusion, ExclusionReason};

/// Eligible candidate indices for one slot, in catalogue order.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SlotEligibility {
    /// Indices into `slot.candidates` that may fill the slot.
    pub eligible: Vec<usize>,
    /// Every excluded candidate, catalogue order, first reason only.
    pub exclusions: Vec<Exclusion>,
}

/// Classify every candidate in one slot's pool.
///
/// `can_do = false` excludes whenever a rating exists, regardless of
/// `require_can_do`: that setting governs only the unrated case (when
/// it is off, an unrated candidate is deliberately assignable; when it
/// is on, unrated is suggestion-only under `confirm` and excluded
/// under `exclude` — either way not assignable here).
/// `will_do_blocks`/`feels_bad_blocks` likewise decide only whether
/// the adapter would show the candidate as a suggestion; neither state is
/// assignable, so both exclude here and the detail says which.
#[must_use]
pub fn eligible_candidates(slot: &SlotInput, settings: EligibilitySettings) -> SlotEligibility {
    let mut eligible = Vec::new();
    let mut exclusions = Vec::new();
    for (index, candidate) in slot.candidates.iter().enumerate() {
        match exclusion(slot, candidate, settings) {
            None => eligible.push(index),
            Some((reason, detail)) => exclusions.push(Exclusion {
                slot_id: slot.id.clone(),
                exercise_id: candidate.exercise_id.clone(),
                reason,
                detail,
            }),
        }
    }
    SlotEligibility {
        eligible,
        exclusions,
    }
}

/// The first hard reason `candidate` cannot fill `slot`, if any.
pub(crate) fn exclusion(
    slot: &SlotInput,
    candidate: &Candidate,
    settings: EligibilitySettings,
) -> Option<(ExclusionReason, Option<String>)> {
    exclusion_for(&slot.permitted_patterns, candidate, settings)
}

/// [`exclusion`] for a pool known only by its permitted patterns.
pub(crate) fn exclusion_for(
    permitted_patterns: &[String],
    candidate: &Candidate,
    settings: EligibilitySettings,
) -> Option<(ExclusionReason, Option<String>)> {
    if candidate.pattern_disabled {
        return Some((
            ExclusionReason::PatternDisabled,
            candidate
                .pattern
                .as_ref()
                .map(|pattern| format!("pattern {pattern} is disabled")),
        ));
    }
    match &candidate.pattern {
        None => {
            return Some((
                ExclusionReason::PatternNotPermitted,
                Some("candidate has no pattern; eligibility cannot permit it".to_string()),
            ));
        }
        Some(pattern) if !permitted_patterns.iter().any(|p| p == pattern) => {
            return Some((
                ExclusionReason::PatternNotPermitted,
                Some(format!(
                    "pattern {pattern} not in permitted patterns {permitted_patterns:?}"
                )),
            ));
        }
        Some(_) => {}
    }
    if candidate.vetoed {
        return Some((
            ExclusionReason::ConstraintVeto,
            candidate.veto_reason.clone(),
        ));
    }
    if candidate.injury_excluded {
        return Some((ExclusionReason::InjuryExcluded, None));
    }
    match candidate.suitability {
        None => {
            if settings.require_can_do {
                let detail = match settings.unrated_mode {
                    UnratedMode::Confirm => {
                        "unrated and can_do is required: suggestion-only, not assignable"
                    }
                    UnratedMode::Exclude => "unrated and can_do is required: excluded",
                };
                Some((ExclusionReason::Unrated, Some(detail.to_string())))
            } else {
                // Deliberately assignable: the athlete opted into
                // unrated selection. Neutral, not optimistic — role
                // quality reads unrated as the neutral class.
                None
            }
        }
        Some(rating) => {
            if !rating.can_do {
                Some((ExclusionReason::CannotDo, None))
            } else if !rating.will_do {
                Some((
                    ExclusionReason::WillDo,
                    Some(
                        if settings.will_do_blocks {
                            "will_do is false: suggestion-only, not assignable"
                        } else {
                            "will_do is false: excluded"
                        }
                        .to_string(),
                    ),
                ))
            } else if rating.feels_bad {
                Some((
                    ExclusionReason::FeelsBad,
                    Some(
                        if settings.feels_bad_blocks {
                            "feels_bad is true: suggestion-only, not assignable"
                        } else {
                            "feels_bad is true: excluded"
                        }
                        .to_string(),
                    ),
                ))
            } else {
                None
            }
        }
    }
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{Role, Suitability};
    use crate::test_support::{candidate, input, slot};

    fn reasons(slot: &SlotInput) -> Vec<(String, ExclusionReason)> {
        let settings = input().settings.eligibility;
        eligible_candidates(slot, settings)
            .exclusions
            .into_iter()
            .map(|e| (e.exercise_id, e.reason))
            .collect()
    }

    #[test]
    fn every_hard_reason_is_named_in_catalogue_order() {
        let mut disabled = candidate("disabled", "squat");
        disabled.pattern_disabled = true;
        let wrong_pattern = candidate("wrong", "hinge");
        let mut vetoed = candidate("vetoed", "squat");
        vetoed.vetoed = true;
        vetoed.veto_reason = Some("synthetic veto".to_string());
        let mut injured = candidate("injured", "squat");
        injured.injury_excluded = true;
        let mut cannot = candidate("cannot", "squat");
        cannot.suitability = Some(Suitability {
            can_do: false,
            will_do: true,
            feels_bad: false,
        });
        let mut wont = candidate("wont", "squat");
        wont.suitability = Some(Suitability {
            can_do: true,
            will_do: false,
            feels_bad: false,
        });
        let mut feels = candidate("feels", "squat");
        feels.suitability = Some(Suitability {
            can_do: true,
            will_do: true,
            feels_bad: true,
        });
        let ok = candidate("ok", "squat");
        let mut s = slot(
            "main",
            Role::Main,
            true,
            vec![
                disabled,
                wrong_pattern,
                vetoed,
                injured,
                cannot,
                wont,
                feels,
                ok,
            ],
        );
        s.permitted_patterns = vec!["squat".to_string()];
        let settings = input().settings.eligibility;
        let result = eligible_candidates(&s, settings);
        assert_eq!(result.eligible, vec![7]);
        assert_eq!(
            reasons(&s),
            vec![
                ("disabled".into(), ExclusionReason::PatternDisabled),
                ("wrong".into(), ExclusionReason::PatternNotPermitted),
                ("vetoed".into(), ExclusionReason::ConstraintVeto),
                ("injured".into(), ExclusionReason::InjuryExcluded),
                ("cannot".into(), ExclusionReason::CannotDo),
                ("wont".into(), ExclusionReason::WillDo),
                ("feels".into(), ExclusionReason::FeelsBad),
            ]
        );
        // Veto detail travels with the exclusion.
        assert_eq!(
            result.exclusions[2].detail.as_deref(),
            Some("synthetic veto")
        );
    }

    #[test]
    fn first_reason_wins_and_unclassified_pattern_is_not_permitted() {
        let mut both = candidate("both", "hinge");
        both.pattern_disabled = true;
        both.vetoed = true;
        let mut unclassified = candidate("mystery", "squat");
        unclassified.pattern = None;
        let mut s = slot("main", Role::Main, true, vec![both, unclassified]);
        s.permitted_patterns = vec!["squat".to_string()];
        assert_eq!(
            reasons(&s),
            vec![
                ("both".into(), ExclusionReason::PatternDisabled),
                ("mystery".into(), ExclusionReason::PatternNotPermitted),
            ]
        );
    }

    #[test]
    fn unrated_depends_on_require_can_do_only() {
        let mut unrated = candidate("unrated", "squat");
        unrated.suitability = None;
        let s = slot("main", Role::Main, true, vec![unrated]);

        let mut settings = input().settings.eligibility;
        settings.require_can_do = false;
        assert_eq!(eligible_candidates(&s, settings).eligible, vec![0]);

        for mode in [UnratedMode::Confirm, UnratedMode::Exclude] {
            settings.require_can_do = true;
            settings.unrated_mode = mode;
            let result = eligible_candidates(&s, settings);
            assert!(result.eligible.is_empty());
            assert_eq!(result.exclusions[0].reason, ExclusionReason::Unrated);
        }
    }
}

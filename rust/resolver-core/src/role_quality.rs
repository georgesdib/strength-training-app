//! Role-quality classes: hierarchy step 3 of the evaluator.
//!
//! Every class is a small ordinal, higher is better, computed exactly
//! as `RESOLVER-ALGORITHM.md` §6.1 specifies. Thresholds, class values,
//! criterion order and role priority are supplied in
//! `settings.role_quality` (exported from
//! `resolver-role-quality.v1.yaml`, since schema v5): a config edit moves
//! this comparison; YAML is authoritative. Missing data returns
//! the scale's neutral class and records a limitation — never
//! evidence of a deficit, a surplus or a complement, and never an
//! optimistic guess.
//!
//! One owner per signal: dwell owns repetition/variation, so nothing
//! here reads dwell counts or last-choice dates. The evaluator owns
//! specificity, exposure, suitability, complementarity, coverage and
//! stimulus-to-fatigue, all computed here from the supplied facts.
//!
//! Roles compare main, then secondary, then accessory; power work is
//! prescribed by intent/quality and takes no part. Within a role,
//! slots compare in template order and criteria in configured order.

use std::collections::BTreeMap;

use crate::input::{Candidate, ResolverInput, Role, RoleQualitySettings, SlotInput};
use crate::output::CriterionClass;

/// Fallback neutral class when a criterion is unknown (filtered out
/// before evaluation; this only guards the search bound). Mechanism,
/// not policy: every real criterion's neutral arrives in the supplied
/// class scales, and an unknown criterion name never reaches scoring.
pub const NEUTRAL: i32 = 2;

/// One chosen slot/candidate pair, borrowed from the input document.
#[derive(Debug, Clone, Copy)]
pub struct Chosen<'a> {
    /// The emitted slot.
    pub slot: &'a SlotInput,
    /// The chosen candidate from that slot's pool.
    pub candidate: &'a Candidate,
    /// Dwell rank of the candidate in its slot (0-based).
    pub rank: u32,
}

/// Criterion names the core knows how to compute, per role. This
/// registry is mechanism (which criteria exist), not policy: the
/// *order* they compare in is supplied YAML
/// (`resolver-role-quality.v1.yaml` criteria), and an empty supplied
/// order is malformed (validation rejects it) — never a compiled
/// canonical order restating the YAML.
#[must_use]
pub fn known_criteria(role: Role) -> &'static [&'static str] {
    match role {
        Role::Main => &["specificity", "exposure", "suitability"],
        Role::Secondary => &["complementarity", "volume_usefulness", "redundancy"],
        Role::Accessory => &["coverage", "productive_volume", "stimulus_to_fatigue"],
        Role::Power => &[],
    }
}

/// Configured criterion order for a role: the supplied settings
/// order, duplicates removed. Unknown criterion names are skipped
/// with a limitation, never guessed at — a config the core does not
/// understand must not silently change the hierarchy. Empty stays
/// empty here; validation rejects it before scoring.
#[must_use]
pub fn criteria_for(input: &ResolverInput, role: Role) -> (Vec<String>, Vec<String>) {
    let configured = match role {
        Role::Main => &input.settings.role_quality.criteria.main,
        Role::Secondary => &input.settings.role_quality.criteria.secondary,
        Role::Accessory => &input.settings.role_quality.criteria.accessory,
        Role::Power => return (Vec::new(), Vec::new()),
    };
    let known = known_criteria(role);
    let names: Vec<String> = configured.clone();
    let mut criteria = Vec::new();
    let mut limitations = Vec::new();
    for name in names {
        if known.contains(&name.as_str()) {
            if !criteria.contains(&name) {
                criteria.push(name);
            }
        } else {
            limitations.push(format!("unknown_criterion:{name}"));
        }
    }
    (criteria, limitations)
}

/// Classes for `assignment[position]` in configured criterion order,
/// plus any missing-data limitations (`code:slot_id`).
#[must_use]
pub fn classes_for(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    position: usize,
    volume_after: &BTreeMap<String, f64>,
    effective_sets: &[u32],
) -> (Vec<CriterionClass>, Vec<String>) {
    let chosen = assignment[position];
    let (criteria, mut limitations) = criteria_for(input, chosen.slot.role);
    let mut classes = Vec::with_capacity(criteria.len());
    for criterion in criteria {
        let (class, limitation) = class_for(
            input,
            assignment,
            position,
            &criterion,
            volume_after,
            effective_sets,
        );
        if let Some(code) = limitation {
            limitations.push(format!("{code}:{}", chosen.slot.id));
        }
        classes.push(CriterionClass { criterion, class });
    }
    (classes, limitations)
}

/// Highest class a criterion can take, for search's optimistic
/// lexicographic bound. Component-wise maxima: a completion's actual
/// class never exceeds these, so an optimistic vector built from them
/// is lexicographically at least any completion's.
#[must_use]
pub fn criterion_max(settings: &RoleQualitySettings, criterion: &str) -> i32 {
    match criterion {
        "specificity" => settings.specificity.max(),
        "exposure" => settings
            .exposure
            .full
            .max(settings.exposure.partial)
            .max(settings.exposure.below_band)
            .max(settings.exposure.missing),
        "suitability" => settings
            .suitability
            .explicit_positive
            .max(settings.suitability.unrated)
            .max(settings.suitability.eligible_with_caution),
        "complementarity" => settings.complementarity.max(),
        "volume_usefulness" => settings.volume_usefulness.max(),
        "redundancy" => settings.redundancy.max(),
        "coverage" => settings.coverage.max(),
        "productive_volume" => settings.productive_volume.max(),
        "stimulus_to_fatigue" => settings.stimulus_to_fatigue.max(),
        _ => NEUTRAL,
    }
}

/// Exact class for a main-role criterion, which depends only on the
/// chosen candidate and its slot (never on the rest of the
/// assignment), so search can use it in its bound before the whole
/// assignment exists.
#[must_use]
pub fn main_criterion_class(
    settings: &RoleQualitySettings,
    chosen: Chosen<'_>,
    criterion: &str,
) -> i32 {
    match criterion {
        "specificity" => specificity(settings, chosen).0,
        "exposure" => exposure(settings, chosen.candidate).0,
        "suitability" => suitability(settings, chosen.candidate),
        _ => NEUTRAL,
    }
}

/// Exact complementarity class for `assignment[position]`; exact once
/// the main lift is known, which is when search's bound uses it.
#[must_use]
pub fn complementarity_class(
    settings: &RoleQualitySettings,
    assignment: &[Chosen<'_>],
    position: usize,
) -> i32 {
    complementarity(settings, assignment, position).0
}

/// Class values only (no entries, no limitation strings), with
/// post-session volume as a slice aligned with
/// `input.constraints.volume.groups`. This is the search hot path:
/// limitations are recomputed once for the winning assignment by
/// [`classes_for`], so dropping them here loses nothing.
#[must_use]
pub fn class_values_for(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    position: usize,
    volume_after: &[f64],
    criteria: &[String],
    effective_sets: &[u32],
) -> Vec<i32> {
    criteria
        .iter()
        .map(|criterion| {
            class_value(
                input,
                assignment,
                position,
                criterion,
                volume_after,
                effective_sets,
            )
        })
        .collect()
}

fn class_value(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    position: usize,
    criterion: &str,
    volume_after: &[f64],
    effective_sets: &[u32],
) -> i32 {
    let settings = &input.settings.role_quality;
    match criterion {
        "specificity" => specificity(settings, assignment[position]).0,
        "exposure" => exposure(settings, assignment[position].candidate).0,
        "suitability" => suitability(settings, assignment[position].candidate),
        "complementarity" => complementarity(settings, assignment, position).0,
        "volume_usefulness" | "productive_volume" => {
            let after = assignment[position]
                .candidate
                .volume_target_key
                .as_ref()
                .and_then(|key| {
                    input
                        .constraints
                        .volume
                        .groups
                        .iter()
                        .position(|group| &group.group == key)
                })
                .and_then(|index| volume_after.get(index).copied());
            volume_contribution(
                input,
                criterion,
                assignment[position],
                after,
                effective_sets[position],
            )
            .0
        }
        "redundancy" => redundancy(settings, assignment, position).0,
        "coverage" => coverage(settings, assignment, position).0,
        "stimulus_to_fatigue" => stimulus_to_fatigue(settings, assignment[position]).0,
        _ => NEUTRAL,
    }
}

fn class_for(
    input: &ResolverInput,
    assignment: &[Chosen<'_>],
    position: usize,
    criterion: &str,
    volume_after: &BTreeMap<String, f64>,
    effective_sets: &[u32],
) -> (i32, Option<&'static str>) {
    let settings = &input.settings.role_quality;
    match criterion {
        "specificity" => specificity(settings, assignment[position]),
        "exposure" => exposure(settings, assignment[position].candidate),
        "suitability" => (suitability(settings, assignment[position].candidate), None),
        "complementarity" => complementarity(settings, assignment, position),
        "volume_usefulness" | "productive_volume" => volume_contribution(
            input,
            criterion,
            assignment[position],
            assignment[position]
                .candidate
                .volume_target_key
                .as_ref()
                .and_then(|key| volume_after.get(key).copied()),
            effective_sets[position],
        ),
        "redundancy" => redundancy(settings, assignment, position),
        "coverage" => coverage(settings, assignment, position),
        "stimulus_to_fatigue" => stimulus_to_fatigue(settings, assignment[position]),
        // criteria_for filters unknown names before this point.
        _ => (NEUTRAL, Some("unknown_criterion")),
    }
}

/// Main: same lift / same lift-group family / same pattern / another
/// permitted pattern, on the supplied specificity scale; unknown
/// previous choice is the scale's neutral.
fn specificity(settings: &RoleQualitySettings, chosen: Chosen<'_>) -> (i32, Option<&'static str>) {
    let scale = &settings.specificity;
    let Some(previous) = &chosen.slot.previous_choice else {
        return (scale.missing, Some("specificity_previous_unknown"));
    };
    let candidate = chosen.candidate;
    if candidate.exercise_id == previous.exercise_id {
        return (scale.value("same_lift"), None);
    }
    if candidate.lift_group_family.is_some()
        && candidate.lift_group_family == previous.lift_group_family
    {
        return (scale.value("same_lift_group"), None);
    }
    match (&candidate.pattern, &previous.pattern) {
        (Some(pattern), Some(previous_pattern)) => {
            if pattern == previous_pattern {
                (scale.value("same_pattern"), None)
            } else {
                (scale.value("other_permitted_pattern"), None)
            }
        }
        _ => (scale.missing, Some("specificity_pattern_unknown")),
    }
}

/// Main: heavy-band intensity with full e1RM quality/age, partial,
/// missing, below the heavy band — thresholds and classes supplied.
/// A band check, not a point estimate; missing inputs are the
/// partial/neutral reading, never full credit.
fn exposure(settings: &RoleQualitySettings, candidate: &Candidate) -> (i32, Option<&'static str>) {
    let cfg = &settings.exposure;
    let Some(inputs) = &candidate.exposure else {
        return (cfg.missing, Some("exposure_missing"));
    };
    let (Some(intensity), Some(quality)) = (inputs.intensity, &inputs.e1rm_quality) else {
        return (cfg.missing, Some("exposure_missing"));
    };
    if intensity < cfg.heavy_band {
        return (cfg.below_band, None);
    }
    if *quality == crate::input::E1rmQuality::Ok
        && inputs
            .e1rm_age_days
            .is_some_and(|age| age <= cfg.e1rm_full_days)
    {
        return (cfg.full, None);
    }
    if inputs
        .e1rm_age_days
        .is_some_and(|age| age <= cfg.e1rm_partial_days)
    {
        return (cfg.partial, None);
    }
    (cfg.below_band, None)
}

/// Main: explicit positive / unrated / eligible with caution,
/// supplied classes.
/// Injury/can/will/feels-bad remain pass/fail filters, never points;
/// a candidate that reached evaluation with a caution rating is one
/// eligibility deliberately admitted.
fn suitability(settings: &RoleQualitySettings, candidate: &Candidate) -> i32 {
    match candidate.suitability {
        None => settings.suitability.unrated,
        Some(rating) if rating.can_do && rating.will_do && !rating.feels_bad => {
            settings.suitability.explicit_positive
        }
        Some(_) => settings.suitability.eligible_with_caution,
    }
}

fn main_chosen<'a>(assignment: &[Chosen<'a>]) -> Option<Chosen<'a>> {
    assignment
        .iter()
        .copied()
        .find(|chosen| chosen.slot.role == Role::Main)
}

/// Secondary: relative to the main lift actually selected. Sharing the
/// main lift's pattern, volume-target key or lift-group family is
/// redundant; a different permitted pattern is complementary; missing
/// taxonomy on either side is neutral. Classes supplied.
fn complementarity(
    settings: &RoleQualitySettings,
    assignment: &[Chosen<'_>],
    position: usize,
) -> (i32, Option<&'static str>) {
    let scale = &settings.complementarity;
    let candidate = assignment[position].candidate;
    let Some(main) = main_chosen(assignment) else {
        return (scale.missing, Some("complementarity_no_main"));
    };
    let (Some(pattern), Some(main_pattern)) = (&candidate.pattern, &main.candidate.pattern) else {
        return (scale.missing, Some("complementarity_missing_taxonomy"));
    };
    if pattern == main_pattern {
        return (scale.value("same_pattern"), None);
    }
    if candidate.volume_target_key.is_some()
        && candidate.volume_target_key == main.candidate.volume_target_key
    {
        return (scale.value("same_pattern"), None);
    }
    if candidate.lift_group_family.is_some()
        && candidate.lift_group_family == main.candidate.lift_group_family
    {
        return (scale.value("same_family"), None);
    }
    (scale.value("complementary"), None)
}

/// Secondary volume usefulness / accessory productive volume: the
/// candidate's sets are removed from its group's post-session volume,
/// so a genuine deficit (below target before, within tolerance after)
/// is 3, already-at-target is redundant 1, and a deficit filled past
/// tolerance is 2. Missing/unusable volume information is neutral 2.
/// The weekly band gate is separate and is not re-scored here.
fn volume_contribution(
    input: &ResolverInput,
    criterion: &str,
    chosen: Chosen<'_>,
    volume_after: Option<f64>,
    effective_sets: u32,
) -> (i32, Option<&'static str>) {
    let settings = &input.settings.role_quality;
    let scale = if criterion == "productive_volume" {
        &settings.productive_volume
    } else {
        &settings.volume_usefulness
    };
    let Some(key) = &chosen.candidate.volume_target_key else {
        return (scale.missing, Some("volume_target_key_missing"));
    };
    let Some(group) = input
        .constraints
        .volume
        .groups
        .iter()
        .find(|group| &group.group == key)
    else {
        return (scale.missing, Some("volume_group_missing"));
    };
    let Some(after) = volume_after else {
        return (scale.missing, Some("volume_group_missing"));
    };
    let target = group.target_sets;
    // Effective sets include any under-MEV addition (issue #96):
    // the added set is real volume and must classify as such.
    let contribution = f64::from(effective_sets);
    if target <= 0.0 || after <= 0.0 || contribution <= 0.0 {
        return (scale.missing, Some("volume_group_unusable"));
    }
    let before = (after - contribution).max(0.0);
    if before >= target {
        (scale.value("redundant"), None)
    } else if scale
        .tolerance
        .is_some_and(|tolerance| after <= target * (1.0 + tolerance))
    {
        (scale.value("fills_deficit"), None)
    } else {
        (scale.value("within_target"), None)
    }
}

/// Other selected non-power exercises, excluding the candidate's own
/// slot, so a candidate is never compared with itself and power work
/// (fixed by quality stop) never makes work redundant or covered.
fn others<'a>(assignment: &[Chosen<'a>], position: usize) -> Vec<Chosen<'a>> {
    assignment
        .iter()
        .enumerate()
        .filter(|(index, chosen)| *index != position && chosen.slot.role != Role::Power)
        .map(|(_, chosen)| *chosen)
        .collect()
}

/// Secondary redundancy, relative to the main lift and the other
/// selected non-power exercises: duplicate pattern/key/family 1,
/// shared primary muscle without a duplicate 2, complementary 3,
/// missing classification neutral 2.
fn redundancy(
    settings: &RoleQualitySettings,
    assignment: &[Chosen<'_>],
    position: usize,
) -> (i32, Option<&'static str>) {
    let scale = &settings.redundancy;
    let candidate = assignment[position].candidate;
    if candidate.pattern.is_none() && candidate.lift_group_family.is_none() {
        return (scale.missing, Some("redundancy_missing_taxonomy"));
    }
    let mut comparable = false;
    let mut partial = false;
    for other in others(assignment, position) {
        let other = other.candidate;
        if other.exercise_id == candidate.exercise_id {
            return (scale.value("duplicate"), None);
        }
        if candidate.pattern.is_some() && other.pattern.is_some() {
            comparable = true;
            if candidate.pattern == other.pattern
                || (candidate.volume_target_key.is_some()
                    && candidate.volume_target_key == other.volume_target_key)
            {
                return (scale.value("duplicate"), None);
            }
        }
        if candidate.lift_group_family.is_some() && other.lift_group_family.is_some() {
            comparable = true;
            if candidate.lift_group_family == other.lift_group_family {
                return (scale.value("duplicate"), None);
            }
        }
        if !candidate.primary_muscles.is_empty() && !other.primary_muscles.is_empty() {
            comparable = true;
            if candidate
                .primary_muscles
                .iter()
                .any(|muscle| other.primary_muscles.contains(muscle))
            {
                partial = true;
            }
        }
    }
    if !comparable {
        (scale.missing, Some("redundancy_missing_taxonomy"))
    } else if partial {
        (scale.value("partial_overlap"), None)
    } else {
        (scale.value("complementary"), None)
    }
}

/// Accessory coverage: a pattern/family already supplied by the main
/// lift or another selected exercise is covered (1); an otherwise
/// uncovered pattern is 3. Missing candidate taxonomy is neutral, and
/// missing taxonomy on every other exercise cannot establish a new
/// uncovered pattern. Symmetric: multiple accessories see each other.
fn coverage(
    settings: &RoleQualitySettings,
    assignment: &[Chosen<'_>],
    position: usize,
) -> (i32, Option<&'static str>) {
    let scale = &settings.coverage;
    let candidate = assignment[position].candidate;
    let Some(pattern) = &candidate.pattern else {
        return (scale.missing, Some("coverage_missing_taxonomy"));
    };
    let mut comparable = false;
    for other in others(assignment, position) {
        let other = other.candidate;
        if other.pattern.is_some() || other.lift_group_family.is_some() {
            comparable = true;
        }
        if other.pattern.as_ref() == Some(pattern) {
            return (scale.value("covered"), None);
        }
        if candidate.lift_group_family.is_some()
            && candidate.lift_group_family == other.lift_group_family
        {
            return (scale.value("covered"), None);
        }
    }
    if comparable {
        (scale.value("uncovered"), None)
    } else {
        (scale.missing, Some("coverage_missing_taxonomy"))
    }
}

/// Accessory stimulus-to-fatigue: two ordinals through a fixed matrix.
/// Stimulus is the supplied provisional 1–3 rating; fatigue is the
/// highest mandatory tax axis (accessory: axial and skill; essential:
/// axial, systemic and skill). Higher stimulus and lower cost are
/// better; incomparable trade-offs share a class instead of inventing
/// a ratio. Missing either input is neutral 2 with a limitation.
fn stimulus_to_fatigue(
    settings: &RoleQualitySettings,
    chosen: Chosen<'_>,
) -> (i32, Option<&'static str>) {
    let scale = &settings.stimulus_to_fatigue;
    let candidate = chosen.candidate;
    let (Some(stimulus), Some(tax)) = (candidate.stimulus_rating, candidate.selection_tax) else {
        return (scale.missing, Some("stimulus_to_fatigue_missing_rating"));
    };
    if !(1..=3).contains(&stimulus) {
        return (scale.missing, Some("stimulus_to_fatigue_missing_rating"));
    }
    let axes = if chosen.slot.essential {
        &settings.tax_mandatory_axes.essential
    } else {
        &settings.tax_mandatory_axes.accessory
    };
    let fatigue = axes
        .iter()
        .map(|axis| match axis.as_str() {
            "axial" => tax.axial,
            "systemic" => tax.systemic,
            "skill" => tax.skill,
            "rom" => tax.rom,
            _ => 0,
        })
        .max()
        .unwrap_or(0);
    // Rows: stimulus high/moderate/low. Columns: fatigue cost
    // low (tax 1) / moderate (2) / high (3+). Matrix values supplied.
    let stimulus_name = match stimulus {
        3 => "high",
        2 => "moderate",
        _ => "low",
    };
    let fatigue_name = match fatigue {
        0 | 1 => "low",
        2 => "moderate",
        _ => "high",
    };
    (
        scale.value(&format!("{stimulus_name}_{fatigue_name}")),
        None,
    )
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{ExposureInputs, PreviousChoice, SelectionTax, Suitability};
    use crate::test_support::{candidate, input, role_quality_settings, slot};

    fn chosen<'a>(slot: &'a SlotInput, candidate: &'a Candidate) -> Chosen<'a> {
        Chosen {
            slot,
            candidate,
            rank: 0,
        }
    }

    #[test]
    fn specificity_ladder_and_neutral_unknown() {
        let mut s = slot("main", Role::Main, true, vec![candidate("a", "squat")]);
        let cand = candidate("a", "squat");
        assert_eq!(
            specificity(&role_quality_settings(), chosen(&s, &cand)).0,
            NEUTRAL
        );
        s.previous_choice = Some(PreviousChoice {
            exercise_id: "a".into(),
            pattern: Some("squat".into()),
            family: None,
            lift_group_family: Some("squat".into()),
            volume_target_key: Some("squat".into()),
            primary_muscles: Vec::new(),
        });
        assert_eq!(
            specificity(&role_quality_settings(), chosen(&s, &cand)).0,
            3,
            "same lift"
        );
        let mut family = candidate("b", "squat_unilateral");
        family.lift_group_family = Some("squat".into());
        assert_eq!(
            specificity(&role_quality_settings(), chosen(&s, &family)).0,
            2,
            "same family"
        );
        let mut pattern = candidate("c", "squat");
        pattern.lift_group_family = Some("other".into());
        assert_eq!(
            specificity(&role_quality_settings(), chosen(&s, &pattern)).0,
            1,
            "same pattern"
        );
        let mut other = candidate("d", "hinge");
        other.lift_group_family = Some("hinge".into());
        assert_eq!(
            specificity(&role_quality_settings(), chosen(&s, &other)).0,
            0,
            "other pattern"
        );
    }

    #[test]
    fn exposure_band_and_missing() {
        let mut cand = candidate("a", "squat");
        assert_eq!(
            exposure(&role_quality_settings(), &cand),
            (1, Some("exposure_missing"))
        );
        let set = |cand: &mut Candidate, intensity, quality, age| {
            cand.exposure = Some(ExposureInputs {
                intensity: Some(intensity),
                e1rm_quality: Some(quality),
                e1rm_age_days: age,
            });
        };
        set(&mut cand, 0.85, crate::input::E1rmQuality::Ok, Some(7));
        assert_eq!(exposure(&role_quality_settings(), &cand).0, 2);
        set(&mut cand, 0.85, crate::input::E1rmQuality::Ok, Some(30));
        assert_eq!(exposure(&role_quality_settings(), &cand).0, 1);
        set(
            &mut cand,
            0.85,
            crate::input::E1rmQuality::Degraded,
            Some(90),
        );
        assert_eq!(exposure(&role_quality_settings(), &cand).0, 0);
        set(&mut cand, 0.70, crate::input::E1rmQuality::Ok, Some(7));
        assert_eq!(
            exposure(&role_quality_settings(), &cand).0,
            0,
            "below heavy band"
        );
    }

    #[test]
    fn suitability_classes() {
        let mut cand = candidate("a", "squat");
        assert_eq!(suitability(&role_quality_settings(), &cand), 3);
        cand.suitability = None;
        assert_eq!(suitability(&role_quality_settings(), &cand), 2);
        cand.suitability = Some(Suitability {
            can_do: true,
            will_do: true,
            feels_bad: true,
        });
        assert_eq!(suitability(&role_quality_settings(), &cand), 1);
    }

    #[test]
    fn complementarity_redundancy_coverage_relative_to_selected() {
        let main_slot = slot("main", Role::Main, true, vec![]);
        let sec_slot = slot("sec", Role::Secondary, true, vec![]);
        let acc_slot = slot("acc", Role::Accessory, false, vec![]);
        let main = candidate("ssb", "squat");
        let mut split = candidate("split", "squat_unilateral");
        split.volume_target_key = Some("squat".into());
        split.lift_group_family = Some("squat".into());
        split.primary_muscles = vec!["quadriceps".into()];
        let bench = candidate("bench", "horizontal_push");
        let assignment = vec![
            chosen(&main_slot, &main),
            chosen(&sec_slot, &split),
            chosen(&acc_slot, &bench),
        ];
        assert_eq!(
            complementarity(&role_quality_settings(), &assignment, 1).0,
            1,
            "same volume key"
        );
        let assignment = vec![
            chosen(&main_slot, &main),
            chosen(&sec_slot, &bench),
            chosen(&acc_slot, &split),
        ];
        assert_eq!(
            complementarity(&role_quality_settings(), &assignment, 1).0,
            3,
            "different pattern"
        );
        assert_eq!(
            coverage(&role_quality_settings(), &assignment, 2).0,
            1,
            "family covered by main"
        );
        // Bench duplicates nothing; muscles differ from squat/split.
        assert_eq!(redundancy(&role_quality_settings(), &assignment, 1).0, 3);
    }

    #[test]
    fn volume_contribution_deficit_redundant_and_missing() {
        let doc = input();
        let s = slot("sec", Role::Secondary, true, vec![]);
        let cand = candidate("a", "squat");
        // Target 6, after 6 (3 done + 3 session): fills deficit.
        assert_eq!(
            volume_contribution(&doc, "volume_usefulness", chosen(&s, &cand), Some(6.0), 3).0,
            3
        );
        // After 12: before this candidate already at target.
        assert_eq!(
            volume_contribution(&doc, "volume_usefulness", chosen(&s, &cand), Some(12.0), 3).0,
            1
        );
        // After 8: deficit filled past 15% tolerance (6.9).
        assert_eq!(
            volume_contribution(&doc, "volume_usefulness", chosen(&s, &cand), Some(8.0), 3).0,
            2
        );
        let mut missing = candidate("b", "hinge");
        missing.volume_target_key = None;
        let (class, limitation) = volume_contribution(
            &doc,
            "volume_usefulness",
            chosen(&s, &missing),
            Some(8.0),
            3,
        );
        assert_eq!(class, NEUTRAL);
        assert_eq!(limitation, Some("volume_target_key_missing"));
    }

    #[test]
    fn stimulus_matrix_and_missing_neutral() {
        let s = slot("acc", Role::Accessory, false, vec![]);
        let mut cand = candidate("a", "horizontal_pull");
        let set = |cand: &mut Candidate, stimulus, axial, skill| {
            cand.stimulus_rating = Some(stimulus);
            cand.selection_tax = Some(SelectionTax {
                axial,
                systemic: 3,
                skill,
                rom: 1,
            });
        };
        set(&mut cand, 3, 1, 1);
        assert_eq!(
            stimulus_to_fatigue(&role_quality_settings(), chosen(&s, &cand)).0,
            4,
            "high/low"
        );
        set(&mut cand, 3, 3, 1);
        assert_eq!(
            stimulus_to_fatigue(&role_quality_settings(), chosen(&s, &cand)).0,
            2,
            "high/high"
        );
        set(&mut cand, 2, 1, 2);
        assert_eq!(
            stimulus_to_fatigue(&role_quality_settings(), chosen(&s, &cand)).0,
            2,
            "moderate/moderate"
        );
        set(&mut cand, 1, 3, 3);
        assert_eq!(
            stimulus_to_fatigue(&role_quality_settings(), chosen(&s, &cand)).0,
            0,
            "low/high"
        );
        cand.stimulus_rating = None;
        assert_eq!(
            stimulus_to_fatigue(&role_quality_settings(), chosen(&s, &cand)),
            (NEUTRAL, Some("stimulus_to_fatigue_missing_rating"))
        );
    }

    #[test]
    fn supplied_thresholds_and_classes_move_the_class() {
        // Issue #88: a supplied config edit must move the class.
        // Heavy band 0.80 -> 0.90 drops a 0.85 exposure below band;
        // volume tolerance 0.15 -> 0.50 turns a past-tolerance fill
        // into fills_deficit; a class edit renames the ordinal.
        let mut settings = role_quality_settings();
        let mut cand = candidate("a", "squat");
        cand.exposure = Some(ExposureInputs {
            intensity: Some(0.85),
            e1rm_quality: Some(crate::input::E1rmQuality::Ok),
            e1rm_age_days: Some(7),
        });
        assert_eq!(exposure(&settings, &cand).0, 2);
        settings.exposure.heavy_band = 0.90;
        assert_eq!(exposure(&settings, &cand).0, 0);
        let mut doc = input();
        let s = slot("sec", Role::Secondary, true, vec![]);
        let cand = candidate("a", "squat");
        assert_eq!(
            volume_contribution(&doc, "volume_usefulness", chosen(&s, &cand), Some(8.0), 3).0,
            2
        );
        doc.settings.role_quality.volume_usefulness.tolerance = Some(0.50);
        assert_eq!(
            volume_contribution(&doc, "volume_usefulness", chosen(&s, &cand), Some(8.0), 3).0,
            3
        );
        doc.settings
            .role_quality
            .volume_usefulness
            .classes
            .insert("fills_deficit".to_string(), 7);
        assert_eq!(
            volume_contribution(&doc, "volume_usefulness", chosen(&s, &cand), Some(8.0), 3).0,
            7
        );
        assert_eq!(
            criterion_max(&doc.settings.role_quality, "volume_usefulness"),
            7
        );
    }

    #[test]
    fn criteria_order_is_configurable_and_unknown_is_a_limitation() {
        let mut doc = input();
        doc.settings.role_quality.criteria.main =
            vec!["suitability".into(), "bogus".into(), "specificity".into()];
        let (criteria, limitations) = criteria_for(&doc, Role::Main);
        assert_eq!(criteria, vec!["suitability", "specificity"]);
        assert_eq!(limitations, vec!["unknown_criterion:bogus"]);
        // Empty supplied order stays empty (validation rejects it);
        // no compiled canonical order restates the YAML policy.
        doc.settings.role_quality.criteria.main = Vec::new();
        assert!(criteria_for(&doc, Role::Main).0.is_empty());
    }
}

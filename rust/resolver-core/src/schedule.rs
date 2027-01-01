//! Which session to build (`--schedule-only`, issue #157 B2/B3).
//!
//! The session type selects the template, so this runs before the resolver input is
//! exported. It picks one of the four rolling identities from recent training, or
//! "accessory only" with the reasons and the fill target when no main lift is
//! eligible. The programme forecast keeps the host's scheduler, so the choice here
//! must stay equal to it.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::eligibility::{self};
use crate::input::{
    BackFlarePolicy, Candidate, CandidateLoadAdjustment, EligibilitySettings, LoadFact,
    LoadFactKind, LoadUnknownReason, SafetyInput,
};
use crate::output::ExclusionReason;
use crate::prepare::{safety_derivation, SafetyDerivation};
use crate::ResolveError;

/// The session type answered when no identity can be scheduled.
pub const ACCESSORY_SESSION_TYPE: &str = "accessory";

const SESSION_TYPES: [&str; 4] = ["squat", "hinge", "bench_squat", "bench_hinge"];
/// Emphasis families in tie-break order.
const FAMILIES: [&str; 3] = ["squat", "hinge", "bench"];
const FAMILY_TARGET: u32 = 2;
/// Recent training days the rotation reads.
const WINDOW: usize = 6;
const VOLUME_FILL_PREFIX: &str = "volume_fill_";

/// The narrow input.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScheduleDocument {
    /// Wire contract version.
    pub schema_version: u32,
    /// The date being scheduled.
    pub date: String,
    /// Planned session type of each training day up to the date, oldest first.
    pub recent_session_types: Vec<String>,
    /// Whether availability checks every slot's pool (`resolver.enabled`) or only
    /// constraints on each template's default main lift.
    pub pool_aware: bool,
    /// The four identities' template facts.
    pub session_types: Vec<ScheduleSessionType>,
    /// Raw safety rows and policy, covering every candidate below.
    pub safety: SafetyInput,
    /// Eligibility policy.
    pub eligibility: EligibilitySettings,
    /// Dwell cap and counters.
    pub dwell: ScheduleDwell,
    /// Facts for the accessory-only answer.
    pub fallback: ScheduleFallback,
}

/// One identity's template.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScheduleSessionType {
    /// One of the four identities.
    pub session_type: String,
    /// Template slots in order.
    pub slots: Vec<ScheduleSlot>,
    /// Slot groups of which one alternative is filled.
    pub choose_one: Vec<ScheduleChoice>,
    /// Patterns the session must cover in distinct slots.
    pub required_patterns: Vec<RequiredPattern>,
    /// The primary-role slot, if the template has one.
    pub main_slot_id: Option<String>,
    /// The template's default main lift.
    pub default_main: Option<ScheduleCandidate>,
}

/// One slot's pool.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScheduleSlot {
    /// Slot id.
    pub id: String,
    /// Essential slot.
    pub essential: bool,
    /// Power slot.
    pub power: bool,
    /// Patterns a candidate may have.
    pub permitted_patterns: Vec<String>,
    /// Pool in catalogue order.
    pub candidates: Vec<ScheduleCandidate>,
}

/// A choose-one group.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScheduleChoice {
    /// Group id.
    pub group: String,
    /// Alternative slot ids.
    pub slot_ids: Vec<String>,
}

/// One required pattern.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RequiredPattern {
    /// Pattern as the policy names it.
    pub pattern: String,
    /// Volume-target key it is matched on.
    pub volume_target_key: String,
}

/// The facts eligibility reads.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScheduleCandidate {
    /// Canonical exercise id.
    pub exercise_id: String,
    /// Movement pattern.
    pub pattern: Option<String>,
    /// Volume-target key.
    pub volume_target_key: Option<String>,
    /// Primary muscles.
    pub primary_muscles: Vec<String>,
    /// Taxonomy boolean properties that hold.
    pub taxonomy_flags: Vec<String>,
}

/// Dwell cap and raw counters.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScheduleDwell {
    /// Candidates at or above it rotate out unless all are.
    pub target: u32,
    /// Counter per exercise.
    pub counts: BTreeMap<String, u32>,
}

/// Facts for the accessory-only fill target.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScheduleFallback {
    /// Configured minimum-session targets.
    pub targets_minutes: Vec<u32>,
    /// The athlete's maximum session time, if one is set.
    pub required_minutes: Option<u32>,
}

/// The choice.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ScheduleOutput {
    /// Wire contract version.
    pub schema_version: u32,
    /// One of the four identities, or `accessory`.
    pub session_type: String,
    /// Why each identity is unavailable; empty reasons are omitted.
    pub reasons: BTreeMap<String, String>,
    /// Fill target of an accessory-only answer.
    pub target_minutes: Option<u32>,
}

struct Context<'a> {
    document: &'a ScheduleDocument,
    safety: SafetyDerivation,
}

/// One slot's classification.
struct SlotPool {
    /// Automatically assignable, or unrated and waiting for a rating.
    usable: Vec<usize>,
    /// Every permitted pattern or candidate is switched off in the registry.
    disabled_only: bool,
}

impl Context<'_> {
    fn candidate(&self, fact: &ScheduleCandidate, essential: bool, power: bool) -> Candidate {
        let mut candidate = blank(fact);
        self.safety.apply(
            &self.document.safety,
            &mut candidate,
            essential,
            power,
            None,
        );
        candidate
    }

    fn pool(&self, slot: &ScheduleSlot) -> SlotPool {
        let settings = self.document.eligibility;
        let candidates: Vec<Candidate> = slot
            .candidates
            .iter()
            .map(|fact| self.candidate(fact, slot.essential, slot.power))
            .collect();
        let mut usable = Vec::new();
        let mut unrated = Vec::new();
        for (index, candidate) in candidates.iter().enumerate() {
            match eligibility::exclusion_for(&slot.permitted_patterns, candidate, settings) {
                None => usable.push(index),
                // Unrated candidates a preview may still offer for rating.
                Some((ExclusionReason::Unrated, _))
                    if settings.unrated_mode == crate::input::UnratedMode::Confirm =>
                {
                    unrated.push(index);
                }
                Some(_) => {}
            }
        }
        if usable.is_empty() {
            usable = unrated;
        }
        if !slot.power {
            let counts = &self.document.dwell.counts;
            let under: Vec<usize> = usable
                .iter()
                .copied()
                .filter(|&index| {
                    counts
                        .get(&candidates[index].exercise_id)
                        .copied()
                        .unwrap_or(0)
                        < self.document.dwell.target
                })
                .collect();
            if !under.is_empty() {
                usable = under;
            }
        }
        let permitted: Vec<&Candidate> = candidates
            .iter()
            .filter(|candidate| {
                candidate
                    .pattern
                    .as_ref()
                    .is_some_and(|pattern| slot.permitted_patterns.contains(pattern))
            })
            .collect();
        let disabled_only = !slot.permitted_patterns.is_empty()
            && (slot
                .permitted_patterns
                .iter()
                .all(|pattern| !self.enabled(pattern))
                || (!permitted.is_empty()
                    && permitted.iter().all(|candidate| candidate.pattern_disabled)));
        SlotPool {
            usable,
            disabled_only,
        }
    }

    fn enabled(&self, pattern: &str) -> bool {
        self.document
            .safety
            .patterns
            .get(pattern)
            .is_some_and(|entry| entry.enabled)
    }

    /// `Ok` when every slot and required pattern can be filled.
    fn structure(&self, session: &ScheduleSessionType) -> Result<(), String> {
        let grouped = |slot_id: &str| {
            session
                .choose_one
                .iter()
                .find(|group| group.slot_ids.iter().any(|id| id == slot_id))
        };
        // Slot pattern keys, one bucket per slot or choose-one group.
        let mut buckets: BTreeMap<String, Vec<String>> = BTreeMap::new();
        let mut filled: Vec<&str> = Vec::new();
        let mut empty_slot = None;
        for slot in &session.slots {
            let pool = self.pool(slot);
            let group = grouped(&slot.id);
            let bucket = group.map_or_else(
                || slot.id.clone(),
                |group| format!("choose_one:{}", group.group),
            );
            let keys = buckets.entry(bucket).or_default();
            if pool.usable.is_empty() {
                if !pool.disabled_only && group.is_none() && empty_slot.is_none() {
                    empty_slot = Some(slot.id.as_str());
                }
                continue;
            }
            filled.push(&slot.id);
            keys.extend(
                pool.usable
                    .iter()
                    .filter_map(|&index| slot.candidates[index].volume_target_key.clone()),
            );
        }

        let structural: Vec<&str> = session
            .slots
            .iter()
            .flat_map(|slot| &slot.candidates)
            .filter_map(|candidate| candidate.volume_target_key.as_deref())
            .collect();
        let mut required: Vec<&str> = Vec::new();
        let mut matchable: Vec<&str> = Vec::new();
        for entry in &session.required_patterns {
            // A switched-off pattern is not required.
            if self
                .document
                .safety
                .patterns
                .get(&entry.pattern)
                .is_some_and(|policy| !policy.enabled)
            {
                continue;
            }
            let key = entry.volume_target_key.as_str();
            if !structural.contains(&key) {
                required.push(key);
                continue;
            }
            // Relaxed when the surviving pools cannot cover it next to the others.
            let mut trial = matchable.clone();
            trial.push(key);
            if assignable(&trial, &buckets) {
                required.push(key);
                matchable.push(key);
            }
        }

        if let Some(slot) = empty_slot {
            return Err(format!(
                "slot '{slot}': no automatically eligible candidate"
            ));
        }
        for group in &session.choose_one {
            if !group
                .slot_ids
                .iter()
                .any(|id| filled.contains(&id.as_str()))
            {
                return Err(format!(
                    "choose_one group '{}': no automatically eligible candidate",
                    group.group
                ));
            }
        }
        if !assignable(&required, &buckets) {
            let missing = required
                .iter()
                .find(|key| !buckets.values().any(|keys| keys.iter().any(|k| k == *key)));
            let detail =
                missing.map_or_else(String::new, |key| format!(" (missing pattern '{key}')"));
            return Err(format!(
                "required patterns cannot be assigned to distinct slots{detail}"
            ));
        }
        Ok(())
    }

    /// `Ok` when the identity may be scheduled as it stands.
    fn available(&self, session: &ScheduleSessionType) -> Result<(), String> {
        if self.document.pool_aware {
            if session.main_slot_id.is_none() {
                return Err("no main slot is defined".to_string());
            }
            return self.structure(session);
        }
        let Some(primary) = &session.default_main else {
            return Ok(());
        };
        let candidate = self.candidate(primary, true, false);
        // A lift the athlete cannot do is vetoed like a recorded constraint.
        if candidate.suitability.is_some_and(|rating| !rating.can_do) {
            return Err("suitability: can_do = 0".to_string());
        }
        match candidate.veto_reason {
            Some(reason) if candidate.vetoed => Err(reason),
            _ => Ok(()),
        }
    }

    fn main_lift_available(&self, session: &ScheduleSessionType) -> bool {
        session
            .slots
            .iter()
            .find(|slot| Some(&slot.id) == session.main_slot_id.as_ref())
            .is_some_and(|slot| !self.pool(slot).usable.is_empty())
    }
}

/// Whether each key can take a distinct bucket.
fn assignable(required: &[&str], buckets: &BTreeMap<String, Vec<String>>) -> bool {
    let adjacency: Vec<Vec<usize>> = required
        .iter()
        .map(|key| {
            buckets
                .values()
                .enumerate()
                .filter(|(_, keys)| keys.iter().any(|k| k == key))
                .map(|(index, _)| index)
                .collect()
        })
        .collect();
    crate::evaluator::max_matching(&adjacency, buckets.len())
        .iter()
        .all(Option::is_some)
}

/// A candidate carrying only the facts eligibility reads.
fn blank(fact: &ScheduleCandidate) -> Candidate {
    Candidate {
        exercise_id: fact.exercise_id.clone(),
        pattern: fact.pattern.clone(),
        volume_target_key: fact.volume_target_key.clone(),
        primary_muscles: fact.primary_muscles.clone(),
        taxonomy_flags: fact.taxonomy_flags.clone(),
        main_lift: false,
        primary_compound: false,
        loadable: false,
        time_based: false,
        spinal_cost: None,
        selection_tax: None,
        demands: BTreeMap::new(),
        dwell_count: 0,
        last_choice_date: None,
        suitability: None,
        vetoed: false,
        veto_reason: None,
        injury_excluded: false,
        pattern_disabled: false,
        e1rm_basis: None,
        load_increment_kg: None,
        stimulus_rating: None,
        exposure: None,
        top_set_would_apply: None,
        top_set_lift_ineligible: false,
        injury_regions: Vec::new(),
        continuity: None,
        load_adjustment: CandidateLoadAdjustment::default(),
        back_flare_policy: BackFlarePolicy::None,
        bodyweight: false,
        decay_factor: 1.0,
        load_fact: LoadFact {
            kind: LoadFactKind::Unknown,
            base_load_kg: None,
            prior_load_kg: None,
            decision: None,
            evidence_ref: None,
            unknown_reason: Some(LoadUnknownReason::NoE1rmBasis),
        },
        direct_erector: false,
        rir_window: None,
        rounding_increment_kg: 0.0,
    }
}

fn family(session_type: &str) -> Option<&'static str> {
    match session_type
        .strip_prefix(VOLUME_FILL_PREFIX)
        .unwrap_or(session_type)
    {
        "squat" => Some("squat"),
        "hinge" => Some("hinge"),
        "bench_squat" | "bench_hinge" => Some("bench"),
        _ => None,
    }
}

/// Share the six-session target over the families that can be trained.
fn targets(available: &[&str]) -> BTreeMap<&'static str, u32> {
    let mut counts: BTreeMap<&'static str, u32> = FAMILIES
        .iter()
        .map(|&name| {
            let target = if available.contains(&name) {
                FAMILY_TARGET
            } else {
                0
            };
            (name, target)
        })
        .collect();
    let missing = FAMILY_TARGET * 3 - counts.values().sum::<u32>();
    let ordered: Vec<&'static str> = FAMILIES
        .iter()
        .copied()
        .filter(|name| available.contains(name))
        .collect();
    for index in 0..missing as usize {
        if let Some(count) = ordered
            .get(index % ordered.len().max(1))
            .and_then(|name| counts.get_mut(name))
        {
            *count += 1;
        }
    }
    counts
}

fn choose_family(recent: &[&str], targets: &BTreeMap<&'static str, u32>) -> &'static str {
    let wanted = |name: &str| targets.get(name).copied().unwrap_or(0) > 0;
    if recent.is_empty() {
        return FAMILIES
            .into_iter()
            .find(|name| wanted(name))
            .unwrap_or("squat");
    }
    let mut counts: BTreeMap<&str, u32> = BTreeMap::new();
    let mut last_seen: BTreeMap<&str, usize> = BTreeMap::new();
    let mut last_family = None;
    for (index, value) in recent.iter().enumerate() {
        let Some(name) = family(value) else {
            continue;
        };
        *counts.entry(name).or_default() += 1;
        last_seen.insert(name, index);
        last_family = Some(name);
    }
    // Keep the squat -> hinge -> bench rhythm while the successor is short.
    let successor = last_family.map(|last| match last {
        "squat" => "hinge",
        "hinge" => "bench",
        _ => "squat",
    });
    if let Some(next) = successor {
        if targets.get(next).copied().unwrap_or(0) > counts.get(next).copied().unwrap_or(0) {
            return next;
        }
    }
    // Otherwise the family seen least recently; `None` (never) sorts first.
    FAMILIES
        .into_iter()
        .filter(|name| wanted(name))
        .min_by_key(|name| last_seen.get(name).copied())
        .unwrap_or("squat")
}

fn bench_identity(recent: &[&str]) -> &'static str {
    let last_bench = recent
        .iter()
        .rev()
        .find(|value| matches!(**value, "bench_squat" | "bench_hinge"));
    match last_bench {
        Some(&"bench_squat") => "bench_hinge",
        Some(_) => "bench_squat",
        None => {
            let count = |name: &str| recent.iter().filter(|value| **value == name).count();
            if count("squat") <= count("hinge") {
                "bench_squat"
            } else {
                "bench_hinge"
            }
        }
    }
}

/// The alternation's pick, or the other bench identity when only that one can be
/// trained.
fn trainable_bench(preferred: &'static str, identities: &[&str]) -> &'static str {
    let other = if preferred == "bench_squat" {
        "bench_hinge"
    } else {
        "bench_squat"
    };
    if !identities.contains(&preferred) && identities.contains(&other) {
        other
    } else {
        preferred
    }
}

/// Choose the session to build.
///
/// # Errors
/// [`ResolveError::InvalidInput`] when the safety facts are malformed, an identity
/// is missing, or the accessory answer has no configured target.
pub fn derive(document: &ScheduleDocument) -> Result<ScheduleOutput, ResolveError> {
    let invalid = |message: &str| ResolveError::InvalidInput {
        message: message.to_string(),
    };
    for name in SESSION_TYPES {
        if !document
            .session_types
            .iter()
            .any(|session| session.session_type == name)
        {
            return Err(invalid(&format!("session_types is missing {name:?}")));
        }
    }
    let (safety, _, _) = safety_derivation(&document.safety, &document.date)?;
    let context = Context { document, safety };

    let mut recent: Vec<&str> = document
        .recent_session_types
        .iter()
        .map(String::as_str)
        .filter(|value| !value.is_empty() && *value != "mixed")
        .collect();
    recent.drain(..recent.len().saturating_sub(WINDOW));

    let mut reasons = BTreeMap::new();
    let mut identities: Vec<&str> = Vec::new();
    for session in &document.session_types {
        match context.available(session) {
            Ok(()) => identities.push(&session.session_type),
            Err(reason) => {
                reasons.insert(session.session_type.clone(), reason);
            }
        }
    }
    if identities.is_empty() {
        // Keep the lower-body session the athlete can still train: any family whose
        // main lift is eligible proceeds with the blocked support slots omitted.
        identities = document
            .session_types
            .iter()
            .filter(|session| context.main_lift_available(session))
            .map(|session| session.session_type.as_str())
            .collect();
    }
    let available: Vec<&str> = identities.iter().filter_map(|name| family(name)).collect();
    if available.is_empty() {
        let fallback = &document.fallback;
        let smallest = fallback
            .targets_minutes
            .iter()
            .copied()
            .min()
            .ok_or_else(|| invalid("fallback.targets_minutes is empty"))?;
        return Ok(ScheduleOutput {
            schema_version: document.schema_version,
            session_type: ACCESSORY_SESSION_TYPE.to_string(),
            reasons,
            target_minutes: Some(
                fallback
                    .required_minutes
                    .map_or(smallest, |required| smallest.min(required)),
            ),
        });
    }

    let chosen = choose_family(&recent, &targets(&available));
    let session_type = if chosen == "bench" {
        trainable_bench(bench_identity(&recent), &identities)
    } else {
        chosen
    };
    Ok(ScheduleOutput {
        schema_version: document.schema_version,
        session_type: session_type.to_string(),
        reasons,
        target_minutes: None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rotation_follows_the_cycle_and_redistributes() {
        let all = targets(&FAMILIES);
        assert_eq!(choose_family(&[], &all), "squat");
        assert_eq!(choose_family(&["squat"], &all), "hinge");
        assert_eq!(choose_family(&["squat", "hinge"], &all), "bench");
        assert_eq!(bench_identity(&["squat", "bench_squat"]), "bench_hinge");
        assert_eq!(bench_identity(&["hinge"]), "bench_squat");
        assert_eq!(bench_identity(&["squat"]), "bench_hinge");
        let no_squat = targets(&["hinge", "bench"]);
        assert_eq!(no_squat.get("hinge"), Some(&3));
        assert_eq!(no_squat.get("bench"), Some(&3));
        assert_eq!(choose_family(&["hinge"], &no_squat), "bench");
        assert_eq!(
            trainable_bench("bench_squat", &["hinge", "bench_hinge"]),
            "bench_hinge"
        );
        assert_eq!(
            trainable_bench("bench_squat", &["bench_squat", "bench_hinge"]),
            "bench_squat"
        );
    }
}

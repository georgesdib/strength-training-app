//! Warm-ups for the edited items of an issued plan (`--plan-only`, issue #157 A3),
//! and the verdict and figures for the amended plan (C2, C4).
//!
//! An amendment changes loads after resolution, so its ramps are rebuilt here from
//! each item's final loads. The item values themselves are read, never changed.

use crate::input::{
    ConstraintRow, ConstraintSeverity, Suitability, SuitabilityRow, WarmupSettings,
};
use crate::output::{Veto, WarmupSet};
use serde::{Deserialize, Serialize};

/// The narrow input: the warm-up settings and the edited items.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanWarmupDocument {
    /// Wire contract version.
    pub schema_version: u32,
    /// Resolved warm-up settings for the plan's date.
    pub warmup: WarmupSettings,
    /// Edited items, answered in order.
    pub items: Vec<EditedItem>,
    /// Facts for judging the whole amended plan (schema v33), if asked.
    pub review: Option<ReviewFacts>,
}

/// The facts an amended plan is judged from.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewFacts {
    /// The plan's date.
    pub date: String,
    /// Every stored constraint record.
    pub constraint_rows: Vec<ConstraintRow>,
    /// Suitability ratings of the plan's exercises.
    pub suitability_rows: Vec<SuitabilityRow>,
    pub suitability_defaults: Suitability,
    /// Planning seconds per working set and per warm-up set.
    pub set_seconds: u32,
    pub warmup_set_seconds: u32,
    /// Every item of the amended plan.
    pub plan_items: Vec<ReviewItem>,
}

/// One item of the amended plan, as stored.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewItem {
    pub exercise_id: String,
    pub pattern: Option<String>,
    pub sets: u32,
    pub rest_s: Option<u32>,
    pub warmup_sets: u32,
    pub load_kg: Option<f64>,
    pub e1rm_kg: Option<f64>,
    pub groups: Vec<ReviewGroup>,
}

/// One set group of a structured item.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReviewGroup {
    pub sets: u32,
    pub load_kg: Option<f64>,
}

/// The verdict and figures for an amended plan.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanReview {
    pub vetoes: Vec<Veto>,
    pub session_minutes: f64,
    /// Set-weighted intensity per plan item, in order.
    pub intensities: Vec<Option<f64>>,
}

/// The facts of one edited item that its ramp depends on.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EditedItem {
    /// Whether the item is essential.
    pub essential: bool,
    /// Loading increment of the exercise.
    pub load_increment_kg: Option<f64>,
    /// The item's summary load.
    pub load_kg: Option<f64>,
    /// Loads of its set groups, if it has any. The heaviest drives the ramp.
    pub group_loads: Vec<f64>,
}

/// Ramps, one list per input item.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanWarmupOutput {
    /// Wire contract version.
    pub schema_version: u32,
    /// Ramps in input order.
    pub warmups: Vec<Vec<WarmupSet>>,
    /// Present when the document asked for a review.
    pub review: Option<PlanReview>,
}

/// Vetoes, minutes and intensities over the stored items.
fn review(facts: &ReviewFacts) -> PlanReview {
    let in_force = crate::prepare::constraints_in_force(&facts.constraint_rows, &facts.date);
    let ratings = crate::prepare::latest_ratings(
        &facts.suitability_rows,
        facts.suitability_defaults,
        &facts.date,
    );
    let mut vetoes = Vec::new();
    let mut seconds = 0.0;
    for item in &facts.plan_items {
        for row in &in_force {
            let forbidden = row.forbidden_exercises.contains(&item.exercise_id)
                || item
                    .pattern
                    .as_ref()
                    .is_some_and(|pattern| row.forbidden_patterns.contains(pattern));
            if row.severity == ConstraintSeverity::HardExclude && forbidden {
                vetoes.push(Veto {
                    exercise_id: item.exercise_id.clone(),
                    reason: format!(
                        "hard_exclude constraint {} ({} {})",
                        row.constraint_id, row.kind, row.region
                    ),
                });
            }
        }
        if ratings.get(&item.exercise_id).is_some_and(|r| !r.can_do) {
            vetoes.push(Veto {
                exercise_id: item.exercise_id.clone(),
                reason: "suitability: can_do = 0".to_string(),
            });
        }
        seconds += f64::from(item.sets)
            * (f64::from(facts.set_seconds) + f64::from(item.rest_s.unwrap_or(0)))
            + f64::from(item.warmup_sets) * f64::from(facts.warmup_set_seconds);
    }
    PlanReview {
        vetoes,
        session_minutes: crate::session_fit::round1(seconds / 60.0),
        intensities: facts
            .plan_items
            .iter()
            .map(|item| {
                let groups: Vec<_> = item.groups.iter().map(|g| (g.sets, g.load_kg)).collect();
                crate::verdict::intensity(item.load_kg, item.e1rm_kg, &groups)
            })
            .collect(),
    }
}

/// Build each edited item's ramp.
#[must_use]
pub fn derive(document: &PlanWarmupDocument) -> PlanWarmupOutput {
    let warmups = document
        .items
        .iter()
        .map(|item| {
            let heaviest = item
                .group_loads
                .iter()
                .copied()
                .reduce(f64::max)
                .or(item.load_kg);
            crate::warmup::ramp_for(
                item.essential,
                item.load_increment_kg,
                heaviest,
                &document.warmup,
            )
        })
        .collect();
    PlanWarmupOutput {
        schema_version: document.schema_version,
        warmups,
        review: document.review.as_ref().map(review),
    }
}

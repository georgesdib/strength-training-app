//! The injury-ceiling bands and per-lift adjustment policy (`load_adjustment`).

use super::node::Node;
use super::problem::Problems;
use crate::rir::WorkingRir;
use serde::Serialize;
use std::collections::BTreeMap;

#[derive(Debug, Clone, Copy, PartialEq, Serialize)]
pub struct FactorBand {
    pub min_score: f64,
    pub factor: f64,
    pub rir_bump: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct LoadAdjustment {
    pub factor_bands: Vec<FactorBand>,
    pub rir_cap: i64,
    pub lift_weights: BTreeMap<String, f64>,
    pub lift_rir_reference: f64,
    pub lift_e1rm_tolerance: f64,
    pub lift_velocity_tolerance: f64,
    pub lift_prior_window_days: i64,
    pub lift_trigger_threshold: f64,
    pub lift_corroborating: Vec<String>,
}

/// Read the policy through `at`, which finds a field by its dotted name. The thresholds document
/// nests the fields and the resolved settings hold them flat; both must pass the same checks.
pub(crate) fn read<'a>(at: &dyn Fn(&str) -> Node<'a>, problems: &mut Problems) -> LoadAdjustment {
    let bands_at = at("factor_bands");
    let factor_bands: Vec<FactorBand> = bands_at
        .items(problems)
        .iter()
        .map(|row| FactorBand {
            min_score: row.at("min_score").number(problems),
            factor: row.at("factor").number(problems),
            rir_bump: row.at("rir_bump").integer(problems),
        })
        .collect();
    check_bands(&bands_at, &factor_bands, problems);

    let cap_at = at("rir_cap");
    let rir_cap = cap_at.integer(problems);
    if !(0..=i64::from(WorkingRir::MAX.get())).contains(&rir_cap) {
        cap_at.problem(
            problems,
            format!(
                "must be a working RIR from 0 to {} (a warm-up is not an effort target)",
                WorkingRir::MAX.get()
            ),
        );
    }

    let mut lift_weights = BTreeMap::new();
    for name in ["e1rm", "rir", "vbt"] {
        let weight = at(&format!("lift.weights.{name}"));
        let value = weight.number(problems);
        if value < 0.0 {
            weight.problem(problems, "must be non-negative");
        }
        lift_weights.insert(name.to_string(), value);
    }
    if lift_weights.values().sum::<f64>() <= 0.0 {
        at("lift.weights").problem(problems, "must be non-negative with a positive total");
    }

    let corroborating_at = at("lift.corroborating");
    let lift_corroborating = corroborating_at.texts(problems);
    let distinct = |index: usize, name: &String| !lift_corroborating[..index].contains(name);
    if lift_corroborating.is_empty()
        || !lift_corroborating
            .iter()
            .enumerate()
            .all(|(index, name)| lift_weights.contains_key(name) && distinct(index, name))
    {
        corroborating_at.problem(problems, "must be a non-empty subset of the weight keys");
    }

    let reference_at = at("lift.rir_reference");
    let lift_rir_reference = reference_at.number(problems);
    if !(0.0..=5.0).contains(&lift_rir_reference) {
        reference_at.problem(problems, "must be on the working RIR scale (0 to 5)");
    }
    // Both divide a ratio deviation; zero or negative would invert the score.
    let mut tolerance = |name: &str| {
        let node = at(name);
        let value = node.number(problems);
        if node.exists() && value <= 0.0 {
            node.problem(problems, "must be positive");
        }
        value
    };
    let lift_e1rm_tolerance = tolerance("lift.e1rm_tolerance");
    let lift_velocity_tolerance = tolerance("lift.velocity_tolerance");
    let trigger_at = at("lift.trigger_threshold");
    let lift_trigger_threshold = trigger_at.number(problems);
    // Only a negative reading may step a load down; a positive trigger would fire on
    // neutral evidence.
    if !(-0.5..=0.0).contains(&lift_trigger_threshold) {
        trigger_at.problem(problems, "must be between -0.5 and 0");
    }
    LoadAdjustment {
        factor_bands,
        rir_cap,
        lift_weights,
        lift_rir_reference,
        lift_e1rm_tolerance,
        lift_velocity_tolerance,
        lift_prior_window_days: at("lift.prior_window_days").integer_from(problems, 1),
        lift_trigger_threshold,
        lift_corroborating,
    }
}

fn check_bands(at: &Node, bands: &[FactorBand], problems: &mut Problems) {
    if bands.is_empty() {
        if at.exists() {
            at.problem(problems, "is empty");
        }
        return;
    }
    if bands
        .windows(2)
        .any(|pair| pair[0].min_score <= pair[1].min_score)
    {
        at.problem(problems, "must be strictly descending by min_score");
    }
    if bands
        .iter()
        .any(|band| !(0.0..=1.0).contains(&band.min_score))
    {
        at.problem(problems, "min_score must be between 0 and 1");
    }
    if bands
        .iter()
        .any(|band| band.factor <= 0.0 || band.factor > 1.0)
    {
        at.problem(problems, "factor must be in (0, 1]");
    }
    if bands.iter().any(|band| band.rir_bump < 0) {
        at.problem(problems, "rir_bump must not be negative");
    }
    // A lower score may never raise the factor or drop the RIR bump, or the one-step-down rule
    // could step a load back up.
    if bands
        .windows(2)
        .any(|pair| pair[0].factor < pair[1].factor || pair[0].rir_bump > pair[1].rir_bump)
    {
        at.problem(
            problems,
            "must be downward-only: factor non-increasing and rir_bump non-decreasing as min_score falls",
        );
    }
}

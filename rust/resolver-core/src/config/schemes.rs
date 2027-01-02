//! Named rep ranges, and which lifts may use the heaviest ones.

use super::exercises::known;
use super::node::Node;
use super::problem::Problems;
use serde::Serialize;
use std::collections::BTreeSet;

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Schemes {
    pub schemes: Vec<RepScheme>,
    /// Schemes that only an essential slot may use.
    pub main_only_schemes: Vec<String>,
    /// The scheme the hinge exception below is about.
    pub maximal_hinge_scheme: String,
    /// Lifts allowed on that scheme although it excludes them, when the setting permits it.
    pub maximal_hinge_exercise_ids: Vec<String>,
    /// Patterns that earn a warning on that scheme.
    pub maximal_hinge_warning_patterns: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RepScheme {
    pub name: String,
    pub label: String,
    pub reps_low: u32,
    pub reps_high: u32,
    pub exclude: Vec<String>,
}

pub(crate) fn read(document: &Node, ids: &BTreeSet<String>, problems: &mut Problems) -> Schemes {
    let lifts = |at: &Node, problems: &mut Problems| {
        let listed = at.distinct_names(problems);
        for id in &listed {
            known(at, id, ids, problems);
        }
        listed
    };
    let all = document.at("schemes");
    let mut schemes: Vec<RepScheme> = Vec::new();
    for (name, at) in all.entries(problems) {
        let reps_at = at.at("reps");
        let reps: Vec<u32> = reps_at
            .items(problems)
            .iter()
            .map(|item| item.count(problems, 1))
            .collect();
        let (low, high) = match reps[..] {
            [low, high] if low <= high => (low, high),
            _ => {
                if reps_at.exists() {
                    reps_at.problem(problems, "must be two numbers, the lower one first");
                }
                (1, 1)
            }
        };
        let excluded_at = at.at("exclude");
        schemes.push(RepScheme {
            label: at
                .at("label")
                .optional_name(problems)
                .unwrap_or_else(|| name.clone()),
            reps_low: low,
            reps_high: high,
            exclude: if excluded_at.exists() {
                lifts(&excluded_at, problems)
            } else {
                Vec::new()
            },
            name,
        });
    }
    if all.exists() && schemes.is_empty() {
        all.problem(problems, "must hold at least one scheme");
    }
    let listed = |at: &Node, name: &String, problems: &mut Problems| {
        if !schemes.iter().any(|scheme| &scheme.name == name) {
            at.problem(problems, format!("'{name}' is not a listed scheme"));
        }
    };
    let main_only_at = document.at("main_only_schemes");
    let main_only_schemes = main_only_at.distinct_names(problems);
    for name in &main_only_schemes {
        listed(&main_only_at, name, problems);
    }
    let hinge_at = document.at("maximal_hinge_scheme");
    let maximal_hinge_scheme = hinge_at.name(problems);
    if !maximal_hinge_scheme.is_empty() {
        listed(&hinge_at, &maximal_hinge_scheme, problems);
    }
    Schemes {
        maximal_hinge_exercise_ids: lifts(&document.at("maximal_hinge_exercise_ids"), problems),
        maximal_hinge_warning_patterns: document
            .at("maximal_hinge_warning_patterns")
            .distinct_names(problems),
        schemes,
        main_only_schemes,
        maximal_hinge_scheme,
    }
}

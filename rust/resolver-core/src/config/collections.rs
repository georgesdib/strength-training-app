//! Groups of exercises a session slot chooses from.
//!
//! A collection states a role and patterns. Its members follow: every exercise with one of the
//! patterns that may take the role. Nothing lists them by hand.

use super::exercises::{Exercise, SESSION_ROLES};
use super::node::Node;
use super::patterns::Patterns;
use super::problem::Problems;
use serde::Serialize;

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Collection {
    pub name: String,
    pub role: String,
    pub patterns: Vec<String>,
    /// Exercise ids by pattern name, then id. The order is fixed but ranks nothing.
    pub members: Vec<String>,
}

pub(crate) fn read(
    document: &Node,
    exercises: &[Exercise],
    patterns: &Patterns,
    problems: &mut Problems,
) -> Vec<Collection> {
    document.schema(problems, "2.0.0");
    let all = document.at("collections");
    let mut collections = Vec::new();
    for (name, at) in all.entries(problems) {
        at.only(problems, &["role", "patterns"]);
        let role = at.at("role").one_of(problems, &SESSION_ROLES);
        let patterns_at = at.at("patterns");
        let wanted = patterns_at.distinct_names(problems);
        for pattern in wanted.iter().filter(|name| patterns.find(name).is_none()) {
            patterns_at.problem(problems, format!("'{pattern}' is not a listed pattern"));
        }
        let mut members: Vec<(&str, &str)> = exercises
            .iter()
            .filter(|exercise| exercise.session_roles.contains(&role))
            .filter_map(|exercise| Some((exercise.pattern.as_deref()?, exercise.id.as_str())))
            .filter(|(pattern, _)| wanted.iter().any(|name| name == pattern))
            .collect();
        members.sort_unstable();
        if patterns_at.exists() && members.is_empty() {
            at.problem(
                problems,
                format!("no exercise has one of these patterns and the session role '{role}'"),
            );
        }
        collections.push(Collection {
            name,
            role,
            patterns: wanted,
            members: members.into_iter().map(|(_, id)| id.to_string()).collect(),
        });
    }
    if all.exists() && collections.is_empty() {
        all.problem(problems, "must hold at least one collection");
    }
    collections
}

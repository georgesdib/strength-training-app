//! Movement patterns: which are in use, which are power work, and where their sets count.

use super::node::Node;
use super::problem::Problems;
use serde::Serialize;
use std::collections::BTreeSet;

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Patterns {
    pub patterns: Vec<Pattern>,
    /// The stop rule of power work that no template slot describes.
    pub quality_stop_default: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Pattern {
    pub name: String,
    /// Exercises of a pattern that is switched off are never chosen.
    pub enabled: bool,
    pub power: bool,
    pub volume_key: String,
}

impl Patterns {
    pub(crate) fn find(&self, name: &str) -> Option<&Pattern> {
        self.patterns.iter().find(|pattern| pattern.name == name)
    }

    pub(crate) fn volume_key(&self, name: &str) -> Option<String> {
        self.find(name).map(|pattern| pattern.volume_key.clone())
    }
}

/// Every pattern of the taxonomy must be listed, so that no exercise silently drops out.
pub(crate) fn read(document: &Node, known: &BTreeSet<String>, problems: &mut Problems) -> Patterns {
    document.schema(problems, "2.0.0");
    document.only(
        problems,
        &[
            "schema_version",
            "patterns",
            "quality_stop_default",
            "power_patterns",
        ],
    );
    let power_at = document.at("power_patterns");
    let power = power_at.distinct_names(problems);
    let listed_at = document.at("patterns");
    let mut patterns: Vec<Pattern> = Vec::new();
    for (name, at) in listed_at.entries(problems) {
        if !known.contains(&name) {
            at.problem(problems, "no exercise in the taxonomy has this pattern");
        }
        at.only(problems, &["enabled", "volume_key"]);
        patterns.push(Pattern {
            enabled: at.at("enabled").boolean(problems),
            power: power.contains(&name),
            volume_key: at.at("volume_key").name(problems),
            name,
        });
    }
    let listed = |name: &String| patterns.iter().any(|pattern| &pattern.name == name);
    for name in known.iter().filter(|name| !listed(name)) {
        listed_at
            .at(name)
            .problem(problems, "is missing; the taxonomy uses this pattern");
    }
    for name in power.iter().filter(|name| !listed(name)) {
        power_at.problem(problems, format!("'{name}' is not a listed pattern"));
    }
    Patterns {
        patterns,
        quality_stop_default: document.at("quality_stop_default").name(problems),
    }
}

//! Names the exercise taxonomy defines, for checking documents that refer to them.

use super::node::Node;
use super::problem::Problems;
use serde_json::Value;
use std::collections::BTreeSet;

#[derive(Debug, Default)]
pub(crate) struct Vocabulary {
    /// Movement patterns of the listed exercises and of the name-matching rules.
    pub(crate) patterns: BTreeSet<String>,
    /// Movement patterns of the listed exercises only.
    pub(crate) exercise_patterns: BTreeSet<String>,
    /// Every property name an exercise uses.
    pub(crate) flags: BTreeSet<String>,
    pub(crate) muscles: BTreeSet<String>,
    pub(crate) exercises: BTreeSet<String>,
}

pub(crate) fn vocabulary(taxonomy: &Node, problems: &mut Problems) -> Vocabulary {
    let mut known = Vocabulary::default();
    for (id, entity) in taxonomy.at("entities").entries(problems) {
        if let Some(pattern) = entity.at("pattern").value().and_then(Value::as_str) {
            known.exercise_patterns.insert(pattern.to_string());
        }
        known.flags.extend(
            entity
                .value()
                .and_then(Value::as_object)
                .into_iter()
                .flat_map(|fields| fields.keys().cloned()),
        );
        let muscles = entity.at("primary_muscles");
        if muscles.exists() {
            known.muscles.extend(muscles.texts(problems));
        }
        known.exercises.insert(id);
    }
    known.patterns.clone_from(&known.exercise_patterns);
    let rules = taxonomy.at("classification_patterns");
    if rules.exists() {
        for rule in rules.items(problems) {
            let pattern = rule.at("synthetic").at("pattern");
            if let Some(pattern) = pattern.value().and_then(Value::as_str) {
                known.patterns.insert(pattern.to_string());
            }
        }
    }
    known
}

//! The raw configuration documents the core owns.

use super::problem::Problems;
use serde_json::{Map, Value};

/// Every core-owned document: the key the host sends it under, and the file name that setting
/// definitions use as their `source`. Files themselves are the host's business.
pub const DOCUMENTS: &[(&str, &str)] = &[
    ("catalogue", "catalogue.v1.yaml"),
    ("continuity_calibration", "continuity-calibration.v1.yaml"),
    ("deload", "deload.v1.yaml"),
    ("e1rm_decay", "e1rm-decay.v1.yaml"),
    ("exercise_demands", "exercises/demands.v1.yaml"),
    ("exercise_demands_local", "exercises/demands.local.yaml"),
    ("exposure", "exposure.v1.yaml"),
    ("fatigue_fitness", "fatigue-fitness.v1.yaml"),
    ("injuries", "injuries.v1.yaml"),
    ("injury_preference", "injury-preference.v1.yaml"),
    ("minimum_session", "minimum-session.v1.yaml"),
    ("patterns", "patterns.v1.yaml"),
    ("programme_rules", "rules/programme.v1.yaml"),
    ("recovery_guard", "recovery-guard.v1.yaml"),
    ("role_quality", "resolver-role-quality.v1.yaml"),
    ("schemes", "templates/schemes.v1.yaml"),
    ("selection", "selection.v1.yaml"),
    ("selection_comparability", "selection-comparability.v1.yaml"),
    ("selection_tax", "selection-tax.v1.yaml"),
    ("session_types", "templates/session-types.v1.yaml"),
    ("settings_defaults", "settings-defaults.v1.yaml"),
    ("settings_registry", "settings-registry.v1.yaml"),
    ("stress", "stress.v1.yaml"),
    ("taxonomy", "exercises/taxonomy.v1.yaml"),
    ("technique_throttle", "technique-throttle.v1.yaml"),
    ("template_resolver", "template-resolver.v1.yaml"),
    ("thresholds", "thresholds.v1.yaml"),
    ("undulation", "templates/undulation.v1.yaml"),
    ("volume", "volume.v1.yaml"),
    ("volume_indirect", "volume-indirect.v1.yaml"),
    ("volume_local", "volume.local.yaml"),
    ("warmup", "warmup.v1.yaml"),
];

/// The documents as the host sent them, keyed by document key.
#[derive(Debug, Clone, Copy)]
pub(crate) struct Documents<'a>(pub(crate) &'a Map<String, Value>);

impl<'a> Documents<'a> {
    /// A document that must be there.
    pub(crate) fn required(self, key: &str, problems: &mut Problems) -> Option<&'a Value> {
        let document = self.0.get(key).filter(|value| !value.is_null());
        if document.is_none() {
            problems.push(key, "", "this configuration document is missing or empty");
        }
        document
    }
}

/// Document key behind the file name a setting definition gives as its `source`.
pub(crate) fn key_for_source(source: &str) -> Option<&'static str> {
    DOCUMENTS
        .iter()
        .find(|(_, file)| *file == source)
        .map(|(key, _)| *key)
}

//! Configuration, resolved by the core (issue #172).
//!
//! The host sends the raw documents it read and the saved settings rows. [`resolve`] applies the
//! defaults and the row for the date, checks everything, and returns either the result or every
//! error it found. The host keeps no second version of these rules.

pub mod catalogue;
mod checks;
pub mod collections;
pub mod demands;
mod documents;
pub mod exercises;
mod injuries;
mod load_adjustment;
mod node;
pub mod patterns;
pub mod policies;
mod problem;
mod profile;
pub mod role_quality;
mod rules;
pub mod schemes;
pub mod sessions;
mod settings;
mod taxonomy;
mod text;
mod volume;

pub use catalogue::Catalogue;
pub use documents::DOCUMENTS;
pub use policies::Policies;
pub use problem::ConfigError;
pub use profile::ResolvedSettings;
pub use settings::{Classification, Kind, SettingDefinition};

use documents::Documents;
use problem::Problems;
use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};

/// Version of the `--config-only` request, separate from the session input's.
pub const CONFIG_SCHEMA_VERSION: u32 = 1;

/// A request to resolve the configuration for one date.
#[derive(Debug, Clone, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ConfigRequest {
    pub config_schema_version: u32,
    /// Raw documents by key; see [`DOCUMENTS`].
    pub documents: Map<String, Value>,
    /// Every saved settings row. The core chooses the one that applies.
    pub settings_rows: Vec<SettingsRow>,
    /// ISO date (`YYYY-MM-DD`).
    pub for_date: String,
    /// Present when the newest row is about to be saved: run the checks a save must pass.
    #[serde(default)]
    pub saving: Option<Saving>,
}

/// One saved settings change. Rows are append-only, so old forms must stay readable.
#[derive(Debug, Clone, PartialEq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SettingsRow {
    /// Absent for a row that is not stored yet.
    pub profile_id: Option<i64>,
    pub effective_from: String,
    pub overrides: Value,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Saving {
    /// The athlete confirmed a change to a safety setting.
    pub guarded_confirmed: bool,
}

/// The configuration in force on the requested date.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ResolvedConfig {
    pub config_schema_version: u32,
    pub definitions: Vec<SettingDefinition>,
    /// Muscle groups with landmark settings, in document order.
    pub landmark_groups: Vec<String>,
    pub settings: ResolvedSettings,
    /// Absent when `policy_errors` holds something. The settings above are still usable then, so
    /// the settings page can open and the athlete can correct a saved value.
    pub policies: Option<Policies>,
    pub policy_errors: Vec<ConfigError>,
    /// Exercises and session templates; absent when `catalogue_errors` holds something. No saved
    /// setting can change them.
    pub catalogue: Option<Catalogue>,
    pub catalogue_errors: Vec<ConfigError>,
}

/// Resolve the configuration, or return every error found.
///
/// # Errors
/// One [`ConfigError`] per problem, each naming its document and key.
pub fn resolve(request: &ConfigRequest) -> Result<ResolvedConfig, Vec<ConfigError>> {
    let mut problems = Problems::default();
    let documents = Documents(&request.documents);
    for key in request.documents.keys() {
        if !DOCUMENTS.iter().any(|(known, _)| known == key) {
            problems.push(key, "", "the core does not own this document");
        }
    }
    let landmark_groups = settings::landmark_groups(documents, &mut problems);
    let definitions = settings::definitions(documents, &landmark_groups, &mut problems);
    if !problems.is_empty() {
        // Without the definitions, every saved change would be reported as unknown.
        return Err(problems.into_errors());
    }
    let settings = profile::resolve(
        &request.settings_rows,
        &request.for_date,
        request.saving,
        &definitions,
        &mut problems,
    );
    if !problems.is_empty() {
        return Err(problems.into_errors());
    }
    let resolved = policies::resolve(
        documents,
        &landmark_groups,
        &definitions,
        &settings,
        &mut problems,
    );
    let (policies, policy_errors) = match problems.finish(resolved) {
        Ok(policies) => (Some(policies), Vec::new()),
        // A change that would break a policy is not saved.
        Err(errors) if request.saving.is_some() => return Err(errors),
        Err(errors) => (None, errors),
    };
    let (catalogue, catalogue_errors) = match catalogue::resolve(documents) {
        Ok(catalogue) => (Some(catalogue), Vec::new()),
        Err(errors) => (None, errors),
    };
    Ok(ResolvedConfig {
        config_schema_version: CONFIG_SCHEMA_VERSION,
        definitions,
        landmark_groups,
        settings,
        policies,
        policy_errors,
        catalogue,
        catalogue_errors,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    /// The smallest documents the settings stage reads.
    fn request(rows: &Value) -> ConfigRequest {
        serde_json::from_value(json!({
            "config_schema_version": CONFIG_SCHEMA_VERSION,
            "for_date": "2026-02-10",
            "settings_rows": rows,
            "documents": {
                "volume": {"landmarks": {"squat": {"mev": 6}, "arms": {"mev": 2}}},
                "settings_defaults": {"schema_version": "1.0.0", "defaults": {"a.count": 3}},
                "settings_registry": {
                    "schema_version": "1.0.0",
                    "settings": [{
                        "key": "a.count", "group": "A", "label": "Count", "kind": "int",
                        "source": "settings-defaults.v1.yaml", "class": "prescription_policy",
                        "default_path": ["defaults", "a.count"], "description": "A count.",
                        "minimum": 1, "maximum": 9
                    }],
                    "templates": [{
                        "over": "landmark_groups",
                        "variants": [{"name": "mev", "path": ["mev"]}],
                        "entry": {
                            "key": "volume.{group}.{name}", "group": "Volume",
                            "label": "{group} {name}", "kind": "float",
                            "source": "volume.v1.yaml", "class": "prescription_policy",
                            "default_path": ["landmarks", "{group}"], "description": "{name}"
                        }
                    }]
                }
            }
        }))
        .expect("a valid request")
    }

    #[test]
    fn templates_follow_the_document_order() {
        let resolved = resolve(&request(&json!([]))).expect("resolves");
        let keys: Vec<&str> = resolved
            .definitions
            .iter()
            .map(|d| d.key.as_str())
            .collect();
        assert_eq!(keys, ["a.count", "volume.squat.mev", "volume.arms.mev"]);
        assert_eq!(resolved.settings.values["volume.squat.mev"], json!(6.0));
    }

    #[test]
    fn every_error_is_reported() {
        let rows = json!([{"profile_id": 1, "effective_from": "2026-01-01",
                           "overrides": {"a.count": 10, "b": 1, "volume.arms.mev": "x"}}]);
        let errors = resolve(&request(&rows)).expect_err("three errors");
        let keys: Vec<&str> = errors.iter().map(|error| error.key.as_str()).collect();
        assert_eq!(keys, ["a.count", "b", "volume.arms.mev"]);
    }

    #[test]
    fn a_row_being_saved_is_newer_than_a_stored_one() {
        let rows = json!([
            {"profile_id": null, "effective_from": "2026-02-10", "overrides": {"a.count": 5}},
            {"profile_id": 8, "effective_from": "2026-02-10", "overrides": {"a.count": 4}},
            {"profile_id": 9, "effective_from": "2026-02-11", "overrides": {"a.count": 6}},
        ]);
        let settings = resolve(&request(&rows)).expect("resolves").settings;
        assert_eq!(settings.values["a.count"], json!(5));
        assert_eq!(settings.applies_until.as_deref(), Some("2026-02-11"));
    }
}

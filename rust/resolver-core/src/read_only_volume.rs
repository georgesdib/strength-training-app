//! Read-only projection of the resolver's volume-history derivations.
//!
//! This accepts the canonical resolver input and runs the same preparation
//! pipeline used for prescription, stopping before assignment search.

use crate::{prepare, ResolverInput, ResolveError, SUPPORTED_SCHEMA_VERSION};
use serde::{Deserialize, Serialize};

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyVolumeOutput {
    pub schema_version: u32,
    pub weekly_volume: serde_json::Value,
    pub under_mev: serde_json::Value,
    pub exposure: serde_json::Value,
}

pub fn derive(input: &ResolverInput) -> Result<ReadOnlyVolumeOutput, ResolveError> {
    let prepared = prepare::prepare(input)?;
    let weekly_volume = serde_json::json!({
        "groups": prepared.constraints.volume.groups.iter().map(|group| {
            serde_json::json!({
                "group": group.group,
                "target_sets": group.target_sets,
                "done_sets": group.done_sets,
            })
        }).collect::<Vec<_>>(),
        "band_low_total_sets": prepared.constraints.volume.band_low_total_sets,
        "band_high_total_sets": prepared.constraints.volume.band_high_total_sets,
    });
    let under_mev = serde_json::to_value(&prepared.under_mev.groups)
        .map_err(|error| ResolveError::InvalidInput {
            message: format!("could not serialise under-MEV facts: {error}"),
        })?;
    let acute_hard_sets: u32 = prepared
        .trims
        .exposure
        .groups
        .iter()
        .map(|group| group.acute_hard_sets)
        .sum();
    let chronic_hard_sets: u32 = prepared
        .trims
        .exposure
        .groups
        .iter()
        .map(|group| group.chronic_hard_sets)
        .sum();
    let exposure = serde_json::json!({
        "acute_hard_sets": acute_hard_sets,
        "chronic_hard_sets": chronic_hard_sets,
        "signal": prepared.trims.exposure.signal,
        "ratio": prepared.trims.exposure.ratio,
        "abstain": prepared.trims.exposure.abstain,
        "groups": prepared.trims.exposure.groups,
    });
    Ok(ReadOnlyVolumeOutput {
        schema_version: SUPPORTED_SCHEMA_VERSION,
        weekly_volume,
        under_mev,
        exposure,
    })
}

#[cfg(test)]
mod tests {
    #[test]
    fn rejects_unknown_schema_before_decoding_full_input() {
        let error = crate::run_read_only_volume_json(r#"{"schema_version":999}"#)
            .expect_err("unknown schema must fail closed");
        assert_eq!(error.error.code(), "unsupported_schema_version");
    }

    #[test]
    fn derives_volume_facts_from_the_canonical_session_fixture() {
        let input = crate::parse_input(include_str!("../../fixtures/session-input.json"))
            .expect("fixture input must parse");
        let output = super::derive(&input).expect("volume facts must derive");
        assert_eq!(output.schema_version, crate::SUPPORTED_SCHEMA_VERSION);
        assert!(
            output.weekly_volume.get("groups").is_some_and(serde_json::Value::is_array)
        );
        assert!(output.under_mev.is_array());
        assert!(
            output.exposure.get("groups").is_some_and(serde_json::Value::is_array)
        );
    }
}

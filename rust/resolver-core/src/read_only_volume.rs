//! Read-only projection of the resolver's volume-history derivations.
//!
//! This accepts the canonical resolver input and runs the same preparation
//! pipeline used for prescription, stopping before assignment search.

use serde::{Deserialize, Serialize};
use crate::{prepare, ResolverInput, ResolveError, SUPPORTED_SCHEMA_VERSION};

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
    let value = serde_json::to_value(&prepared).map_err(|error| ResolveError::InvalidInput {
        message: format!("could not serialise prepared volume facts: {error}"),
    })?;
    let extract = |pointer: &str, label: &str| {
        value.pointer(pointer).cloned().ok_or_else(|| ResolveError::InvalidInput {
            message: format!("prepared input has no {label} facts"),
        })
    };
    Ok(ReadOnlyVolumeOutput {
        schema_version: SUPPORTED_SCHEMA_VERSION,
        weekly_volume: extract("/constraints/volume", "weekly volume")?,
        under_mev: extract("/under_mev/groups", "under-MEV")?,
        exposure: extract("/trims/exposure", "exposure")?,
    })
}

//! Narrow read-only volume-history contract (schema v27).
//!
//! Read-only volume, under-MEV and exposure surfaces need the same
//! derivations as `prepare`, but never a session document: no slots, no
//! candidate pools, no selection search and no unrelated resolver state.
//! This document carries only the clean historical working sets and the
//! volume/injury policy those derivations read. The core runs the shared
//! volume-history calculations over it, not `prepare`.
//!
//! The canonical prescription path converts its `ResolverInput` volume,
//! continuity and safety facts into the same internal shape, so both paths
//! use one implementation of weekly volume, under-MEV and exposure policy.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

use crate::input::{
    BreakRow, BudgetPolicy, ExemptionRow, ExerciseLink, ExposureGroupFact, ExposurePolicy,
    ExposureSignal, UnderMevGroup, VolumeLedgerPolicy,
};
use crate::ResolveError;

/// The narrow read-only volume-history input document.
///
/// Every block is the raw policy or clean working-set fact the weekly
/// volume, under-MEV and exposure derivations read. Candidate pools,
/// suitability, slots, dwell, DUP, VBT, deload decisions, spinal inputs and
/// the rest of `ResolverInput` are deliberately absent.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyVolumeDocument {
    /// Wire schema version; must match `SUPPORTED_SCHEMA_VERSION`.
    pub schema_version: u32,
    /// Session date the facts are judged at, ISO `YYYY-MM-DD`.
    pub date: String,
    /// Clean working-set rows at or before `date`. Warm-up rows never
    /// travel; missing RIR is explicit `None`.
    pub continuity_sets: Vec<ReadOnlyVolumeSet>,
    /// Declared breaks intersecting the under-MEV/exposure union window,
    /// with the cancellation closure in both directions.
    pub breaks: Vec<BreakRow>,
    /// Applied-deload dates inside the exposure window.
    pub deload_applied_dates: Vec<String>,
    /// Current-week volume exemptions.
    pub exemptions: Vec<ExemptionRow>,
    /// Every taxonomy exercise's volume projection.
    pub exercise_projection: BTreeMap<String, ReadOnlyVolumeProjection>,
    /// Resolved volume/budget/exposure policy (no spinal policy).
    pub policy: ReadOnlyVolumePolicy,
    /// Weekly band tolerance (`constraints.volume.tolerance`).
    pub tolerance: f64,
    /// Whether under-MEV progression is enabled.
    pub under_mev_enabled: bool,
    /// Injury facts that identify blocked volume groups.
    pub injury: ReadOnlyVolumeInjury,
}

/// One clean historical working set for volume-history derivations.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyVolumeSet {
    pub set_id: u64,
    pub session_id: String,
    pub exercise_id: String,
    /// ISO date the set was performed.
    pub date: String,
    /// Recorded RIR cell; `None` is unknown, never easy or hard.
    pub rir: Option<f64>,
    /// Continuity rows are working sets by construction.
    pub is_working_set: bool,
}

/// One taxonomy exercise's volume projection fields.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyVolumeProjection {
    pub pattern: Option<String>,
    pub volume_target_key: Option<String>,
    pub primary_muscles: Vec<String>,
    pub taxonomy_flags: Vec<String>,
}

/// Resolved policy the weekly volume, under-MEV and exposure derivations read.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyVolumePolicy {
    pub volume: VolumeLedgerPolicy,
    pub budget: BudgetPolicy,
    pub exposure: ExposurePolicy,
}

/// Narrow injury facts: configured regions in configured order and the
/// bounded known-as-of symptom rows that decide which regions are active.
/// The core derives the active-region facts and the blocked groups from these
/// rows; no precomputed active list or treatment decision travels on the wire.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyVolumeInjury {
    pub symptom_rows: Vec<ReadOnlyVolumeSymptomRow>,
    pub injury_regions: Vec<ReadOnlyVolumeInjuryRegion>,
}

/// One known-as-of injury symptom row, without attribution or display fields.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyVolumeSymptomRow {
    pub log_id: u64,
    pub region: String,
    pub logged_on: String,
    pub recorded_on: String,
    pub timing: String,
    pub level: u8,
}

/// One configured injury region's direct-link policy for blocked groups.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyVolumeInjuryRegion {
    pub region: String,
    pub signal_enabled: bool,
    pub max_entry_age_days: u32,
    pub direct: ExerciseLink,
}

/// Core-derived read-only volume-history facts.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyVolumeOutput {
    /// Wire schema version echoed from the input document.
    pub schema_version: u32,
    /// Weekly budget facts: per-managed-group targets/done plus total band.
    pub weekly_volume: ReadOnlyWeeklyVolume,
    /// Under-MEV landmark facts in sorted group order.
    pub under_mev: Vec<UnderMevGroup>,
    /// Exposure facts: acute/chronic hard sets, ratio, signal, abstain and groups.
    pub exposure: ReadOnlyExposureFacts,
}

/// Weekly volume budget facts over the managed ledger groups.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyWeeklyVolume {
    pub groups: Vec<ReadOnlyVolumeGroupFact>,
    pub band_low_total_sets: f64,
    pub band_high_total_sets: f64,
}

/// One managed group's derived weekly target and completed sets.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyVolumeGroupFact {
    pub group: String,
    pub target_sets: f64,
    pub done_sets: f64,
}

/// Derived exposure facts, with the note-rounded per-group rows.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyExposureFacts {
    pub acute_hard_sets: u32,
    pub chronic_hard_sets: u32,
    pub ratio: Option<f64>,
    pub signal: ExposureSignal,
    pub abstain: Vec<String>,
    pub groups: Vec<ExposureGroupFact>,
}

/// Derive the read-only volume, under-MEV and exposure facts.
///
/// This runs the shared volume-history calculations directly over the narrow
/// document. It never builds a `ResolverInput`, invokes `prepare`, constructs
/// candidate pools or runs assignment search.
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown version,
/// [`ResolveError::InvalidInput`] for malformed rows or policy.
pub fn derive(document: &ReadOnlyVolumeDocument) -> Result<ReadOnlyVolumeOutput, ResolveError> {
    crate::volume_history::derive_read_only_volume(document)
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;

    #[test]
    fn rejects_unknown_schema_before_decoding_narrow_fields() {
        let error = crate::run_read_only_volume_json(r#"{"schema_version":999}"#)
            .expect_err("unknown schema must fail closed");
        assert_eq!(error.error.code(), "unsupported_schema_version");
    }

    #[test]
    fn rejects_full_resolver_state_unknown_to_the_narrow_contract() {
        let error =
            serde_json::from_str::<ReadOnlyVolumeDocument>(r#"{"schema_version":27,"slots":[]}"#)
                .expect_err("full resolver fields must not decode");
        assert!(error.to_string().contains("slots"), "{error}");
        let error = serde_json::from_str::<ReadOnlyVolumeDocument>(
            r#"{"schema_version":27,"candidates":[]}"#,
        )
        .expect_err("candidate pools must not decode");
        assert!(error.to_string().contains("candidates"), "{error}");
    }
}

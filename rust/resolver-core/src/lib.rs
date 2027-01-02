//! `resolver-core`: the pure Rust resolver experiment (issue #80).
//!
//! Input document in, output document out. No I/O, no clock, no file or
//! database access. Eventually intended to compile unchanged for on-device
//! and server use; for now it is an experiment judged by the owner.
//!
//! Principles (see `rust/README.md` and
//! `docs/technical/methodology/RESOLVER-ALGORITHM.md`): finite explicit
//! candidate pools, hard feasibility before soft comparison, lexicographic
//! hierarchy with no composite score, one owner per signal, missing data
//! neutral/unknown and never optimistic. Non-determinism is acceptable:
//! reproducibility from input is not required, though an optional dwell seed
//! can pin the draw for tests.
//!
//! P1 delivered the selection core; P2 adds clean modifiers, load
//! solving, top-set structure, warm-ups, volume ledger and time —
//! computed once for the winning assignment, never in search. Issue #98
//! PR 1 adds the [`prepare`] pass: the adapter supplies raw dated facts and
//! resolved YAML policy, and the core derives the hinge day, block week,
//! DUP plan/scheme, competition window and top-set RIR, top-set eligibility,
//! exposure and continuity before selection. Issue #98 PR 2 extends
//! `prepare` to the safety facts: injury/flare/back-flare state,
//! eligibility/veto/suitability/injury facts and the per-lift ceiling,
//! derived from raw dated rows and resolved policy. Issue #98 PR 3
//! extends it to training history ([`history`]): last-used, the
//! e1RM basis and decay, load facts, per-lift components and the
//! continuity calibration, derived from bounded raw history rows;
//! schema v22 supplies the adapter's mutable dwell counter. Issue #98
//! PR 4 extends it to volume history ([`volume_history`]): weekly
//! volume target/done/band, under-MEV landmarks, exposure/MRV/spinal
//! trim facts and scaled spinal spent, derived from continuity sets
//! plus the raw volume block. Issue #98 PR 5 extends it to the
//! deload decision ([`deload`]): scheduled occurrence, acceptance
//! overlay, reactive spinal/local triggers, precedence and scope,
//! derived from raw schedule/ledger rows and resolved policy
//! (schema v23); the core returns structured facts, never copy.
//!
//! # Document contract
//!
//! The input document ([`input::ResolverInput`], schema v23) carries raw
//! dated facts and resolved YAML policy: session and session-type mapping,
//! calendar facts, raw undulation/scheme policy, raw safety rows/policy,
//! slots with finite raw candidate pools, choose-one groups, constraints
//! and settings. [`resolve`](crate::resolve())
//! runs `prepare` and then the selection pipeline;
//! [`resolve::resolve_document`] expects already prepared input. Unknown
//! schema versions and unknown fields are rejected, never guessed.
//! A read-only surface that will not issue a session supplies a
//! narrow [`DeloadDocument`] instead — only the raw rows and
//! resolved policy the deload derivation reads — and
//! [`derive_deload_document`] runs that one derivation over it.
//! Read-only volume/under-MEV/exposure surfaces similarly supply a
//! narrow [`ReadOnlyVolumeDocument`] (clean working sets, bounded
//! volume rows and policy, and bounded injury facts), and
//! [`derive_read_only_volume`] runs the shared volume-history
//! calculations over it without `prepare` or selection search.
//! Output ([`output::ResolverOutput`]) is a resolved assignment or a typed
//! infeasibility naming the hard constraint and slot. Diagnostics — exclusions with reasons,
//! dwell ordering, search statistics, quality-key breakdown — are
//! first-class output, reconstructible from the document alone.
//! Input rejection is a separate [`ErrorDocument`]; infeasibility is a
//! successful output, not an error.
//!
//! RIR is typed (schema v11, [`rir`]): absolute effort targets
//! are [`WorkingRir`] (0..=5, plain integers on the wire) and a
//! warm-up is [`Rir::WarmUp`] (`"warm_up"`), never the stored
//! RIR 6 sentinel (DEC-RIR-01/05), which the adapter stamps at
//! the storage boundary only.
//!
//! Full reference: `rust/README.md` in the repository. Principles:
//! `docs/technical/methodology/RESOLVER-ALGORITHM.md`; tracking issue #80.

pub mod accessory_shape;
pub mod catalogue;
pub mod config;
pub mod dates;
pub mod deload;
pub mod dwell;
pub mod eligibility;
pub mod evaluator;
pub mod history;
pub mod input;
pub mod loads;
pub mod modifiers;
pub mod output;
pub mod plan_warmups;
pub mod prepare;
pub mod programme;
pub mod read_only_context;
pub mod read_only_history;
pub mod read_only_volume;
pub mod resolve;
pub mod rir;
pub mod role_quality;
pub mod schedule;
pub mod search;
pub mod session_fit;
pub mod time;
pub mod top_set;
pub mod vbt;
pub mod vbt_targets;
mod velocity;
mod verdict;
pub mod volume;
pub mod volume_history;
pub mod warmup;

#[cfg(test)]
mod test_support;

use serde::de::DeserializeOwned;
use serde::{Deserialize, Serialize};

pub use deload::{DeloadDocument, DerivedDeload};
pub use input::{ResolverInput, SetFlag, VbtInput, SUPPORTED_SCHEMA_VERSION};
pub use output::ResolverOutput;
pub use read_only_context::{ReadOnlyContextDocument, ReadOnlyContextOutput};
pub use read_only_volume::{
    ReadOnlyExposureFacts, ReadOnlyVolumeDocument, ReadOnlyVolumeGroupFact, ReadOnlyVolumeOutput,
    ReadOnlyWeeklyVolume,
};
pub use rir::{Rir, WorkingRir};
pub use vbt::{VbtCalibrationOut, VbtDocument};

/// Typed failure to even attempt resolution. Distinct from infeasibility,
/// which is a successful output document.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(tag = "code", rename_all = "snake_case", deny_unknown_fields)]
pub enum ResolveError {
    /// `schema_version` is present but not a version this build understands.
    /// Rejected, never guessed.
    UnsupportedSchemaVersion {
        found: serde_json::Value,
        supported: Vec<u32>,
    },
    /// The document is not a valid input document (bad JSON, missing or
    /// mistyped fields, unknown fields).
    InvalidInput { message: String },
    /// The configuration documents or saved settings are wrong. Lists every problem found.
    InvalidConfig { errors: Vec<config::ConfigError> },
}

impl ResolveError {
    #[must_use]
    pub fn code(&self) -> &'static str {
        match self {
            Self::UnsupportedSchemaVersion { .. } => "unsupported_schema_version",
            Self::InvalidInput { .. } => "invalid_input",
            Self::InvalidConfig { .. } => "invalid_config",
        }
    }
}

impl std::fmt::Display for ResolveError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::UnsupportedSchemaVersion { found, supported } => {
                write!(
                    f,
                    "unsupported schema_version {found}; supported: {supported:?}"
                )
            }
            Self::InvalidInput { message } => write!(f, "invalid input: {message}"),
            Self::InvalidConfig { errors } => {
                write!(f, "invalid configuration:")?;
                for error in errors {
                    write!(f, " [{} {}] {}", error.document, error.key, error.message)?;
                }
                Ok(())
            }
        }
    }
}

impl std::error::Error for ResolveError {}

/// Error document emitted by the CLI shell: `{"status":"error","error":{...}}`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ErrorDocument {
    pub status: ErrorStatus,
    pub error: ResolveError,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ErrorStatus {
    Error,
}

impl From<ResolveError> for ErrorDocument {
    fn from(error: ResolveError) -> Self {
        Self {
            status: ErrorStatus::Error,
            error,
        }
    }
}

/// Parse and validate an input document from JSON text.
///
/// The schema version is checked before the rest of the document is decoded,
/// so an unknown version is reported as such even if the body would also
/// fail to decode under this build's types.
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown version,
/// [`ResolveError::InvalidInput`] for anything else malformed.
pub fn parse_input(json: &str) -> Result<ResolverInput, ResolveError> {
    parse_versioned(json)
}

/// Parse and validate a narrow VBT calibration document from JSON text.
///
/// The schema-version check is the same as for the full resolver input: an
/// unknown version is reported before the rest of the document is decoded.
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown version,
/// [`ResolveError::InvalidInput`] for anything else malformed.
pub fn parse_vbt_input(json: &str) -> Result<VbtInput, ResolveError> {
    parse_versioned(json)
}

fn parse_versioned<T: DeserializeOwned>(json: &str) -> Result<T, ResolveError> {
    let value: serde_json::Value =
        serde_json::from_str(json).map_err(|e| ResolveError::InvalidInput {
            message: e.to_string(),
        })?;
    let found = value
        .get("schema_version")
        .cloned()
        .ok_or_else(|| ResolveError::InvalidInput {
            message: "missing schema_version".to_string(),
        })?;
    if found.as_u64() != Some(u64::from(SUPPORTED_SCHEMA_VERSION)) {
        return Err(ResolveError::UnsupportedSchemaVersion {
            found,
            supported: vec![SUPPORTED_SCHEMA_VERSION],
        });
    }
    serde_json::from_value(value).map_err(|e| ResolveError::InvalidInput {
        message: e.to_string(),
    })
}

/// Resolve the configuration for one date from raw documents and saved settings changes.
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown request version,
/// [`ResolveError::InvalidInput`] for a malformed request and
/// [`ResolveError::InvalidConfig`] with every configuration error found.
pub fn resolve_config(json: &str) -> Result<config::ResolvedConfig, ResolveError> {
    let invalid = |error: serde_json::Error| ResolveError::InvalidInput {
        message: error.to_string(),
    };
    let request: config::ConfigRequest = serde_json::from_str(json).map_err(invalid)?;
    if request.config_schema_version != config::CONFIG_SCHEMA_VERSION {
        return Err(ResolveError::UnsupportedSchemaVersion {
            found: request.config_schema_version.into(),
            supported: vec![config::CONFIG_SCHEMA_VERSION],
        });
    }
    config::resolve(&request).map_err(|errors| ResolveError::InvalidConfig { errors })
}

/// [`resolve_config`] with the CLI's error document.
///
/// # Errors
/// The typed error document for any [`resolve_config`] failure.
pub fn run_config_json(json: &str) -> Result<config::ResolvedConfig, ErrorDocument> {
    resolve_config(json).map_err(ErrorDocument::from)
}

/// Resolve one session: eligibility, dwell, exhaustive search and
/// the lexicographic evaluator (P1 selection core; loads stubbed
/// until P2). See [`resolve::resolve_document`] for the pipeline and
/// the typed-infeasibility rules.
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown version,
/// [`ResolveError::InvalidInput`] for a structurally malformed
/// document. Hard-constraint failure is the `infeasible` output
/// variant, not an error.
pub fn resolve(input: &ResolverInput) -> Result<ResolverOutput, ResolveError> {
    let prepared = prepare::prepare(input)?;
    let mut output = resolve::resolve_document(&prepared)?;
    // Load catalogue (schema v26, issue #137): same call, only
    // when requested (iOS issuance), best effort — derivation
    // failure omits the catalogue with a typed error and never
    // fails a resolved plan. An infeasible plan issues nothing,
    // so no catalogue is derived for it.
    if prepared.catalogue.is_some() {
        if let ResolverOutput::Resolved {
            load_catalogue,
            load_catalogue_error,
            ..
        } = &mut output
        {
            match catalogue::derive_catalogue(&prepared) {
                Ok(derived) => *load_catalogue = Some(Box::new(derived)),
                Err(error) => *load_catalogue_error = Some(error),
            }
        }
    }
    Ok(output)
}

/// Derive only the deload decision/preview facts for one full
/// session document: `prepare` derivation, no selection search.
///
/// Read-only surfaces that report standing deload state supply a
/// narrow [`DeloadDocument`] instead ([`derive_deload_document`]);
/// this entry remains the full-document reference the narrow
/// derivation is corpus-checked against.
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown version,
/// [`ResolveError::InvalidInput`] for a structurally malformed
/// document or malformed raw facts/policy.
pub fn derive_deload(input: &ResolverInput) -> Result<DerivedDeload, ResolveError> {
    let prepared = prepare::prepare(input)?;
    prepared
        .deload
        .derived
        .ok_or_else(|| ResolveError::InvalidInput {
            message: "deload derivation produced no facts".to_string(),
        })
}

/// Parse a narrow deload-only document from JSON text. The schema
/// version is checked before the rest of the document is decoded,
/// exactly as for a session document.
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown version,
/// [`ResolveError::InvalidInput`] for anything else malformed.
pub fn parse_deload_document(json: &str) -> Result<DeloadDocument, ResolveError> {
    let value: serde_json::Value =
        serde_json::from_str(json).map_err(|e| ResolveError::InvalidInput {
            message: e.to_string(),
        })?;
    let found = value
        .get("schema_version")
        .cloned()
        .ok_or_else(|| ResolveError::InvalidInput {
            message: "missing schema_version".to_string(),
        })?;
    if found.as_u64() != Some(u64::from(SUPPORTED_SCHEMA_VERSION)) {
        return Err(ResolveError::UnsupportedSchemaVersion {
            found,
            supported: vec![SUPPORTED_SCHEMA_VERSION],
        });
    }
    serde_json::from_value(value).map_err(|e| ResolveError::InvalidInput {
        message: e.to_string(),
    })
}

/// Derive the deload facts from a narrow document: the same
/// derivation `prepare` runs inside a session document, over only
/// the rows and policy it reads. No selection search runs.
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown version,
/// [`ResolveError::InvalidInput`] for malformed raw facts/policy.
pub fn derive_deload_document(document: &DeloadDocument) -> Result<DerivedDeload, ResolveError> {
    deload::derive_deload_document(document)
}

/// Convenience for shells: narrow-document JSON text in, deload
/// facts or the typed error document out. No selection search runs.
///
/// # Errors
/// Returns the typed [`ErrorDocument`] the shell should emit.
pub fn run_deload_document_json(json: &str) -> Result<DerivedDeload, ErrorDocument> {
    let document = parse_deload_document(json).map_err(ErrorDocument::from)?;
    derive_deload_document(&document).map_err(ErrorDocument::from)
}

/// Narrow weekly spinal-cost document in, facts or typed error out.
///
/// # Errors
/// Returns the typed [`ErrorDocument`] the shell should emit.
pub fn run_read_only_spinal_json(
    json: &str,
) -> Result<read_only_history::ReadOnlySpinalOutput, ErrorDocument> {
    let document = parse_versioned(json).map_err(ErrorDocument::from)?;
    read_only_history::derive_spinal(&document).map_err(ErrorDocument::from)
}

/// Narrow edited-item document in, warm-up ramps or typed error out.
///
/// # Errors
/// Returns the typed [`ErrorDocument`] the shell should emit.
pub fn run_plan_warmups_json(json: &str) -> Result<plan_warmups::PlanWarmupOutput, ErrorDocument> {
    let document = parse_versioned(json).map_err(ErrorDocument::from)?;
    Ok(plan_warmups::derive(&document))
}

/// Narrow scheduling document in, the session choice or typed error out.
///
/// # Errors
/// Returns the typed [`ErrorDocument`] the shell should emit.
pub fn run_schedule_json(json: &str) -> Result<schedule::ScheduleOutput, ErrorDocument> {
    let document = parse_versioned(json).map_err(ErrorDocument::from)?;
    schedule::derive(&document).map_err(ErrorDocument::from)
}

/// Narrow continuity document in, calibration or typed error out.
///
/// # Errors
/// Returns the typed [`ErrorDocument`] the shell should emit.
pub fn run_read_only_continuity_json(
    json: &str,
) -> Result<read_only_history::ReadOnlyContinuityOutput, ErrorDocument> {
    let document = parse_versioned(json).map_err(ErrorDocument::from)?;
    read_only_history::derive_continuity(&document).map_err(ErrorDocument::from)
}

/// Parse and derive the narrow read-only programme and injury context.
///
/// # Errors
/// Returns the typed [`ErrorDocument`] for an unsupported schema version or a
/// malformed context document, exactly as the CLI shell emits it.
pub fn run_read_only_context_json(json: &str) -> Result<ReadOnlyContextOutput, ErrorDocument> {
    let document: ReadOnlyContextDocument = parse_versioned(json).map_err(ErrorDocument::from)?;
    read_only_context::derive(&document).map_err(ErrorDocument::from)
}

/// Parse a narrow read-only volume-history document from JSON text. The schema
/// version is checked before the rest of the document is decoded.
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown version,
/// [`ResolveError::InvalidInput`] for anything else malformed.
pub fn parse_read_only_volume_document(json: &str) -> Result<ReadOnlyVolumeDocument, ResolveError> {
    parse_versioned(json)
}

/// Derive read-only volume, under-MEV and exposure facts from a narrow
/// document without preparing a session or running selection search.
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown version,
/// [`ResolveError::InvalidInput`] for malformed rows or policy.
pub fn derive_read_only_volume(
    document: &ReadOnlyVolumeDocument,
) -> Result<ReadOnlyVolumeOutput, ResolveError> {
    read_only_volume::derive(document)
}

/// Convenience for shells: narrow volume-history document JSON text in,
/// volume facts or the typed error document out. No selection search runs.
///
/// # Errors
/// Returns the typed [`ErrorDocument`] the shell should emit.
pub fn run_read_only_volume_json(json: &str) -> Result<ReadOnlyVolumeOutput, ErrorDocument> {
    let document = parse_read_only_volume_document(json).map_err(ErrorDocument::from)?;
    derive_read_only_volume(&document).map_err(ErrorDocument::from)
}

/// Convenience for shells: JSON text in, output-or-error document out.
///
/// # Errors
/// Returns the typed [`ErrorDocument`] the shell should emit.
pub fn run_json(json: &str) -> Result<ResolverOutput, ErrorDocument> {
    let input = parse_input(json).map_err(ErrorDocument::from)?;
    resolve(&input).map_err(ErrorDocument::from)
}

/// Calibrate VBT targets for one input document without running the
/// search. Used by read-only status surfaces.
///
/// # Errors
/// [`ResolveError`] when the document is unsupported or malformed.
pub fn calibrate_vbt(input: &VbtInput) -> Result<VbtDocument, ResolveError> {
    let session_date = history::validate_vbt_input(input)?;
    let derived = vbt_targets::derive_vbt(&input.history, session_date);
    Ok(VbtDocument {
        schema_version: SUPPORTED_SCHEMA_VERSION,
        vbt: derived.out,
    })
}

/// JSON convenience for the calibration-only CLI mode.
///
/// # Errors
/// Returns the typed [`ErrorDocument`] the shell should emit.
pub fn run_vbt_json(json: &str) -> Result<VbtDocument, ErrorDocument> {
    let input = parse_vbt_input(json).map_err(ErrorDocument::from)?;
    calibrate_vbt(&input).map_err(ErrorDocument::from)
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::*;
    use crate::output::*;
    use crate::test_support::rir;

    const FIXTURE_INPUT: &str = include_str!("../../fixtures/session-input.json");
    const FIXTURE_OUTPUT: &str = include_str!("../../fixtures/session-output-resolved.json");
    const VBT_FIXTURE_INPUT: &str = include_str!("../../fixtures/vbt-input.json");
    const INPUT_SCHEMA: &str = include_str!("../../schema/resolver-input.schema.json");
    const OUTPUT_SCHEMA: &str = include_str!("../../schema/resolver-output.schema.json");
    const VBT_INPUT_SCHEMA: &str = include_str!("../../schema/vbt-input.schema.json");

    fn minimal_input() -> ResolverInput {
        crate::test_support::input()
    }

    #[test]
    fn vbt_input_round_trips_and_calibrates() {
        let input = parse_vbt_input(VBT_FIXTURE_INPUT).unwrap();
        let document = calibrate_vbt(&input).unwrap();
        assert_eq!(document.schema_version, SUPPORTED_SCHEMA_VERSION);
        assert_eq!(
            document.vbt.window_days,
            input.history.vbt_policy.window_days
        );
        assert_eq!(
            document.vbt.full.params.reps_min,
            input.history.vbt_policy.reps_min
        );
        let schema: serde_json::Value = serde_json::from_str(VBT_INPUT_SCHEMA).unwrap();
        assert_eq!(
            schema["properties"]["schema_version"]["const"],
            SUPPORTED_SCHEMA_VERSION
        );
        for field in ["e1rm_applicable", "e1rm_policy", "vbt_policy", "vbt_sets"] {
            assert!(
                schema["properties"]["history"]["properties"]
                    .get(field)
                    .is_some(),
                "narrow VBT history schema is missing {field}"
            );
        }
    }

    #[test]
    fn input_round_trips_through_json() {
        let mut input = minimal_input();
        // Core-derived fields are not on the wire; this test round-trips
        // the raw document, so clear the one test-support default that is
        // normally filled by `prepare`.
        input.constraints.top_set.top_rir = None;
        // Volume-history derived fields (schema v22) likewise.
        input.constraints.spinal.spent = 0.0;
        for group in &mut input.constraints.volume.groups {
            group.target_sets = 0.0;
            group.done_sets = 0.0;
        }
        input.constraints.volume.band_low_total_sets = 0.0;
        input.constraints.volume.band_high_total_sets = 0.0;
        input.under_mev.groups.clear();
        input.trims.exposure.signal = ExposureSignal::Unknown;
        input.trims.exposure.ratio = None;
        input.trims.exposure.abstain.clear();
        input.trims.exposure.groups.clear();
        for group in &mut input.trims.mrv.groups {
            group.prior_sets = 0;
        }
        input.trims.spinal.week.clear();
        input.trims.spinal.prior_cost = 0.0;
        input.trims.spinal.prior_mix.clear();
        input.modifiers.flare = None;
        input.modifiers.continuity_calibration = crate::input::ContinuityCalibration::default();
        for candidate in &mut input.slots[0].candidates {
            candidate.suitability = None;
            candidate.dwell_count = 0;
        }
        let json = serde_json::to_string(&input).unwrap();
        let back = parse_input(&json).unwrap();
        assert_eq!(input, back);
    }

    #[test]
    fn optional_seed_round_trips_and_defaults_absent() {
        let mut input = minimal_input();
        input.settings.dwell.seed = None;
        assert_eq!(input.settings.dwell.seed, None);
        input.settings.dwell.seed = Some(42);
        let json = serde_json::to_string(&input).unwrap();
        assert_eq!(parse_input(&json).unwrap().settings.dwell.seed, Some(42));
    }

    #[test]
    fn unknown_schema_version_is_a_typed_error() {
        let err = parse_input(r#"{"schema_version": 99}"#).unwrap_err();
        assert_eq!(err.code(), "unsupported_schema_version");
        match err {
            ResolveError::UnsupportedSchemaVersion { found, supported } => {
                assert_eq!(found, serde_json::json!(99));
                assert_eq!(supported, vec![SUPPORTED_SCHEMA_VERSION]);
            }
            other => panic!("unexpected error: {other:?}"),
        }
    }

    #[test]
    fn non_integer_schema_version_is_rejected_not_guessed() {
        let err = parse_input(r#"{"schema_version": "1"}"#).unwrap_err();
        assert_eq!(err.code(), "unsupported_schema_version");
    }

    #[test]
    fn missing_schema_version_is_invalid_input() {
        let err = parse_input(r#"{}"#).unwrap_err();
        assert_eq!(err.code(), "invalid_input");
    }

    #[test]
    fn working_rir_above_the_scale_is_rejected_at_decode() {
        // Schema v11: absolute RIR fields are WorkingRir, so a
        // supplied 6 — the stored warm-up sentinel (DEC-RIR-01) —
        // is malformed input wherever it appears, including a
        // YAML-supplied technique cap: policy cannot widen the
        // working scale, and no validation pass has to remember
        // a ceiling check for it.
        for path in [
            "/slots/0/scheme/rir_low",
            "/session_fit/technique/rir_cap",
            "/session_fit/technique/rir_floor",
            "/settings/load_adjustment/rir_cap",
            "/settings/modifiers/flare_rir_floor",
            "/deload/config/primary_rir_cap",
            "/constraints/top_set/fallback_above_rir",
        ] {
            let mut value = serde_json::to_value(minimal_input()).unwrap();
            *value.pointer_mut(path).unwrap() = serde_json::json!(6);
            let err = parse_input(&value.to_string()).unwrap_err();
            assert_eq!(err.code(), "invalid_input", "{path}");
        }
    }

    #[test]
    fn unknown_fields_are_rejected() {
        let mut value = serde_json::to_value(minimal_input()).unwrap();
        value["surprise"] = serde_json::json!(true);
        let err = parse_input(&value.to_string()).unwrap_err();
        assert_eq!(err.code(), "invalid_input");
    }

    #[test]
    fn resolve_returns_real_selection_with_diagnostics() {
        let output = resolve(&minimal_input()).unwrap();
        match output {
            ResolverOutput::Resolved {
                schema_version,
                assignment,
                diagnostics,
                warnings,
                ..
            } => {
                assert_eq!(schema_version, SUPPORTED_SCHEMA_VERSION);
                assert_eq!(assignment.len(), 1);
                assert!(diagnostics.quality_key.is_some());
                assert_eq!(diagnostics.search_order, vec!["main"]);
                assert!(warnings.iter().any(|w| w.code == "needs_load_basis"));
            }
            other => panic!("unexpected output: {other:?}"),
        }
    }

    #[test]
    fn resolve_rejects_hand_built_unknown_version() {
        let mut input = minimal_input();
        input.schema_version = 1;
        assert_eq!(
            resolve(&input).unwrap_err().code(),
            "unsupported_schema_version"
        );
    }

    #[test]
    fn resolved_and_infeasible_outputs_round_trip() {
        let resolved = ResolverOutput::Resolved {
            schema_version: SUPPORTED_SCHEMA_VERSION,
            adapter: Box::new(AdapterFacts {
                candidates: Vec::new(),
                vbt: crate::vbt_targets::empty_calibration(&minimal_input().history.vbt_policy),
            }),
            omitted_required_patterns: Vec::new(),
            assignment: vec![SlotAssignment {
                slot_id: "squat_main".to_string(),
                exercise_id: "synthetic_squat".to_string(),
                sets: 3,
                reps_low: 3,
                reps_high: 5,
                rir_low: Some(rir(2)),
                rir_high: Some(rir(3)),
                load_kg: Some(112.5),
                load_unknown_reason: None,
                needs_load_basis: false,
                adjusted_e1rm_kg: Some(140.0),
                effective_rir: Some(rir(2)),
                modifier_reasons: Vec::new(),
                dup_scheme_name: None,
                under_mev_added_sets: 0,
                accessory_fill_sets: 0,
                accessory_capped_sets: 0,
                load_reduction: LoadReduction::default(),
                flare_state: crate::output::FlareState::None,
                dose: None,
                load_stack_capped: false,
                warmups: vec![WarmupSet {
                    load_kg: Some(55.0),
                    reps: 5,
                    rir: Rir::WarmUp,
                }],
                top_set: Some(TopSetBlock {
                    status: TopSetStatus::Applied,
                    reason: None,
                    top_set: Some(SetGroup {
                        sets: 1,
                        reps_low: 3,
                        reps_high: 5,
                        rir: Some(rir(1)),
                        load_kg: Some(120.0),
                    }),
                    back_offs: vec![SetGroup {
                        sets: 2,
                        reps_low: 3,
                        reps_high: 5,
                        rir: Some(rir(2)),
                        load_kg: Some(102.5),
                    }],
                }),
                velocity: None,
            }],
            volume_ledger: vec![VolumeLedgerEntry {
                group: "squat".to_string(),
                target_sets: 7.5,
                done_before_sets: 3.0,
                session_sets: 3.0,
                after_sets: 6.0,
                band_low_sets: 6.5,
                band_high_sets: 8.5,
                position: BandPosition::Under,
                deficit_sets: 1.5,
                surplus_sets: 0.0,
            }],
            time_estimate_minutes: 62.5,
            verdict: Box::new(crate::output::Verdict {
                athlete_state_recorded: false,
                vetoes: Vec::new(),
                warnings: Vec::new(),
                issues: Vec::new(),
                spinal_over_cap: false,
                session_minutes: 62.5,
                load_stack: Vec::new(),
                intensities: std::collections::BTreeMap::new(),
            }),
            load_catalogue: None,
            load_catalogue_error: None,
            diagnostics: Diagnostics {
                exclusions: vec![Exclusion {
                    slot_id: "squat_main".to_string(),
                    exercise_id: "synthetic_other".to_string(),
                    reason: ExclusionReason::CannotDo,
                    detail: None,
                }],
                dwell_ordering: vec![DwellOrdering {
                    slot_id: "squat_main".to_string(),
                    entries: vec![DwellEntry {
                        exercise_id: "synthetic_squat".to_string(),
                        pattern: Some("squat".to_string()),
                        dwell_count: 1,
                        weight: 0.96,
                        draw_key: 0.5,
                        last_choice: false,
                        rank: 0,
                    }],
                    seed_used: Some(42),
                    all_at_cap: false,
                }],
                search: SearchStats {
                    nodes_visited: 12,
                    assignments_evaluated: 3,
                    node_budget: 200_000,
                    budget_bound: false,
                    exhaustive: true,
                    pruned_spinal: 0,
                    pruned_required_pattern: 0,
                    pruned_bound: 0,
                },
                quality_key: Some(QualityKeyBreakdown {
                    band_inside: true,
                    top_set_intent_satisfied: Some(true),
                    role_classes: vec![RoleClassEntry {
                        slot_id: "squat_main".to_string(),
                        role: Role::Main,
                        criteria: vec![CriterionClass {
                            criterion: "specificity".to_string(),
                            class: 3,
                        }],
                    }],
                    volume_error: Some(0.05),
                    time_over_target_minutes: 0.0,
                    injury_load: None,
                    warning_count: 0,
                    rank_cost: 0,
                    spinal_total: 1.5,
                    volume_total_after_sets: 6.0,
                    time_estimate_minutes: 62.5,
                    stable_order: vec!["squat_main=synthetic_squat".to_string()],
                    limitations: Vec::new(),
                }),
                search_order: vec!["squat_main".to_string()],
                undulation: None,
                under_mev: UnderMevOutcome::default(),
                deload: None,
                deload_suggestion: None,
                deload_evaluation: None,
                load_adjustment: LoadAdjustmentOutcome::default(),
                back_flare: None,
                load_stack: crate::output::LoadStackOutcome {
                    floor: 0.8,
                    capped: Vec::new(),
                },
                trims: None,
                spinal_week: None,
                technique: None,
                minimum: None,
                time_fit: None,
                continuity: crate::output::ContinuityOutcome::default(),
                accessory_only: crate::output::AccessoryOnlyOutcome::default(),
                accessory_shape: None,
                limitations: Vec::new(),
            },
            warnings: Vec::new(),
        };
        let json = serde_json::to_string(&resolved).unwrap();
        assert_eq!(
            serde_json::from_str::<ResolverOutput>(&json).unwrap(),
            resolved
        );

        let infeasible = ResolverOutput::Infeasible {
            schema_version: SUPPORTED_SCHEMA_VERSION,
            infeasibility: Infeasibility {
                constraint: InfeasibleConstraint::NoEligibleCandidate,
                slot_id: Some("squat_main".to_string()),
                detail: "every candidate excluded".to_string(),
            },
            diagnostics: Diagnostics::empty(),
            warnings: Vec::new(),
        };
        let json = serde_json::to_string(&infeasible).unwrap();
        assert_eq!(
            serde_json::from_str::<ResolverOutput>(&json).unwrap(),
            infeasible
        );
    }

    #[test]
    fn error_document_round_trips() {
        let doc = ErrorDocument::from(ResolveError::UnsupportedSchemaVersion {
            found: serde_json::json!(99),
            supported: vec![SUPPORTED_SCHEMA_VERSION],
        });
        let json = serde_json::to_string(&doc).unwrap();
        assert!(json.contains(r#""status":"error""#));
        assert!(json.contains(r#""code":"unsupported_schema_version""#));
        assert_eq!(serde_json::from_str::<ErrorDocument>(&json).unwrap(), doc);
    }

    #[test]
    fn synthetic_fixture_parses_and_resolves_to_fixture_selection() {
        // Fixed-seed fixture: the selection, exclusions, search stats
        // and quality classes are exact. Dwell draw floats are not
        // compared bit-for-bit (exp/powf last bits vary by platform),
        // and neither is `supplied_load_ratio` (its last bit varies by
        // build profile); the fixture output document is the recorded
        // sample.
        let input = parse_input(FIXTURE_INPUT).unwrap();
        assert_eq!(input.schema_version, SUPPORTED_SCHEMA_VERSION);
        assert!(!input.slots.is_empty());
        assert!(!input.choose_one_groups.is_empty());
        let output = resolve(&input).unwrap();
        let expected: ResolverOutput = serde_json::from_str(FIXTURE_OUTPUT).unwrap();
        match (output, expected) {
            (
                ResolverOutput::Resolved {
                    mut assignment,
                    diagnostics,
                    warnings,
                    ..
                },
                ResolverOutput::Resolved {
                    assignment: mut expected_assignment,
                    diagnostics: expected_diagnostics,
                    warnings: expected_warnings,
                    ..
                },
            ) => {
                for item in assignment.iter_mut().chain(&mut expected_assignment) {
                    let ratio = &mut item.load_reduction.supplied_load_ratio;
                    *ratio = (*ratio * 1e12).round() / 1e12;
                }
                assert_eq!(assignment, expected_assignment);
                assert_eq!(diagnostics.exclusions, expected_diagnostics.exclusions);
                assert_eq!(diagnostics.search, expected_diagnostics.search);
                assert_eq!(diagnostics.search_order, expected_diagnostics.search_order);
                assert_eq!(
                    diagnostics
                        .quality_key
                        .as_ref()
                        .map(|key| &key.role_classes),
                    expected_diagnostics
                        .quality_key
                        .as_ref()
                        .map(|key| &key.role_classes)
                );
                assert_eq!(warnings, expected_warnings);
            }
            other => panic!("unexpected outputs: {other:?}"),
        }
    }

    /// Hand-written JSON schemas stay in sync with the Rust types at the
    /// level P1 can check cheaply: both parse, name the same required
    /// top-level fields the types require, and the fixture carries every
    /// required input field.
    #[test]
    fn json_schemas_cover_required_fields() {
        let input_schema: serde_json::Value = serde_json::from_str(INPUT_SCHEMA).unwrap();
        let required: Vec<&str> = input_schema["required"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap())
            .collect();
        assert_eq!(
            required,
            [
                "schema_version",
                "session",
                "slots",
                "choose_one_groups",
                "constraints",
                "modifiers",
                "undulation",
                "under_mev",
                "deload",
                "settings",
                "trims",
                "session_fit",
                "calendar",
                "safety",
                "history",
                "volume"
            ]
        );
        let fixture: serde_json::Value = serde_json::from_str(FIXTURE_INPUT).unwrap();
        for field in &required {
            assert!(fixture.get(field).is_some(), "fixture missing {field}");
        }
        let properties = input_schema["properties"].as_object().unwrap();
        for field in &required {
            assert!(properties.contains_key(*field), "schema missing {field}");
        }
        // Candidate facts the issue names must exist in the schema.
        let candidate_props = input_schema["$defs"]["candidate"]["properties"]
            .as_object()
            .unwrap();
        for field in [
            "exercise_id",
            "pattern",
            "volume_target_key",
            "primary_muscles",
            "spinal_cost",
            "selection_tax",
            "demands",
            "load_increment_kg",
            "stimulus_rating",
            "bodyweight",
            "direct_erector",
            "rir_window",
            "rounding_increment_kg",
            "taxonomy_flags",
        ] {
            assert!(
                candidate_props.contains_key(field),
                "candidate missing {field}"
            );
        }
        for field in [
            "exposure",
            "top_set_would_apply",
            "top_set_lift_ineligible",
            "continuity",
            "suitability",
            "vetoed",
            "veto_reason",
            "injury_excluded",
            "pattern_disabled",
            "injury_regions",
            "back_flare_policy",
            "dwell_count",
            "last_choice_date",
            "e1rm_basis",
            "load_adjustment",
            "decay_factor",
            "load_fact",
        ] {
            assert!(
                !candidate_props.contains_key(field),
                "core-derived candidate field {field} must not be on the wire"
            );
        }

        // Volume-history derived fields (schema v22) are not on
        // the wire either; the raw `volume` block replaces them.
        let defs = &input_schema["$defs"];
        assert!(defs.get("volume").is_some());
        assert!(!defs["underMevInput"]["properties"]
            .as_object()
            .unwrap()
            .contains_key("groups"));
        for field in ["signal", "ratio", "abstain", "groups"] {
            assert!(!defs["exposureTrimFacts"]["properties"]
                .as_object()
                .unwrap()
                .contains_key(field));
        }
        for field in ["week", "prior_cost", "prior_mix"] {
            assert!(!defs["spinalTrimFacts"]["properties"]
                .as_object()
                .unwrap()
                .contains_key(field));
        }
        assert!(!defs["mrvGroupFact"]["properties"]
            .as_object()
            .unwrap()
            .contains_key("prior_sets"));
        let constraints = &defs["constraints"]["properties"];
        assert!(!constraints["spinal"]["properties"]
            .as_object()
            .unwrap()
            .contains_key("spent"));
        for field in ["band_low_total_sets", "band_high_total_sets"] {
            assert!(!constraints["volume"]["properties"]
                .as_object()
                .unwrap()
                .contains_key(field));
        }
        // No duplicated key lists: ledger order comes from budget.weekly_target
        // and managed groups from the landmarks (issue #98 PR 4 follow-up).
        let ledger_policy = defs["volume"]["properties"]["policy"]["properties"]["volume"]
            ["properties"]
            .as_object()
            .unwrap();
        for field in ["keys", "managed_keys"] {
            assert!(
                !ledger_policy.contains_key(field),
                "volume policy {field} must not be on the wire"
            );
        }

        // Deload derived fields (schema v23) are not on the wire;
        // raw policy/schedule rows replace the supplied decision.
        let deload_input = defs["deloadInput"]["properties"].as_object().unwrap();
        for field in ["applied", "suggestion"] {
            assert!(
                !deload_input.contains_key(field),
                "deload {field} must not be on the wire"
            );
        }
        for field in ["config", "policy", "schedule"] {
            assert!(deload_input.contains_key(field), "deload missing {field}");
        }

        let output_schema: serde_json::Value = serde_json::from_str(OUTPUT_SCHEMA).unwrap();
        assert!(output_schema["$defs"].get("deloadEvaluation").is_some());
        let statuses: Vec<&str> = output_schema["oneOf"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| {
                v["properties"]["status"]["const"]
                    .as_str()
                    .expect("each output variant pins its status")
            })
            .collect();
        assert_eq!(statuses, ["resolved", "infeasible"]);

        // Schema v11 typed RIR: both schemas pin the version,
        // bound working RIR at 5, and state warm-up rungs as
        // "warm_up" — the stored numeric sentinel appears in
        // neither document.
        assert_eq!(
            input_schema["properties"]["schema_version"]["const"],
            SUPPORTED_SCHEMA_VERSION
        );
        for variant in output_schema["oneOf"].as_array().unwrap() {
            assert_eq!(
                variant["properties"]["schema_version"]["const"],
                SUPPORTED_SCHEMA_VERSION
            );
        }
        for schema in [&input_schema, &output_schema] {
            let working = &schema["$defs"]["workingRir"];
            assert_eq!(working["minimum"], 0);
            assert_eq!(working["maximum"], 5);
        }
        let warmup_rir = &output_schema["$defs"]["slotAssignment"]["properties"]["warmups"]
            ["items"]["properties"]["rir"];
        assert_eq!(warmup_rir["const"], "warm_up");
    }
}

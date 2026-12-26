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
//! P0 delivers the schema only: [`resolve`] validates the schema version and
//! returns a typed `not_implemented` output with empty diagnostics.
//!
//! # Document contract
//!
//! Input ([`input::ResolverInput`]) is fully resolved facts: session, slots
//! with finite raw candidate pools, choose-one groups, constraints and
//! settings. Nothing requires interpreting config, YAML or history. Unknown
//! schema versions and unknown fields are rejected, never guessed.
//! Output ([`output::ResolverOutput`]) is a resolved assignment, a typed
//! infeasibility naming the hard constraint and slot, or (P0 only) an
//! explicit not-implemented marker. Diagnostics — exclusions with reasons,
//! dwell ordering, search statistics, quality-key breakdown — are
//! first-class output, reconstructible from the document alone.
//! Input rejection is a separate [`ErrorDocument`]; infeasibility is a
//! successful output, not an error.
//!
//! Full reference: `rust/README.md` in the repository. Principles:
//! `docs/technical/methodology/RESOLVER-ALGORITHM.md`; tracking issue #80.

pub mod input;
pub mod output;

use serde::{Deserialize, Serialize};

pub use input::{ResolverInput, SUPPORTED_SCHEMA_VERSION};
pub use output::ResolverOutput;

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
}

impl ResolveError {
    #[must_use]
    pub fn code(&self) -> &'static str {
        match self {
            Self::UnsupportedSchemaVersion { .. } => "unsupported_schema_version",
            Self::InvalidInput { .. } => "invalid_input",
        }
    }
}

impl std::fmt::Display for ResolveError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::UnsupportedSchemaVersion { found, supported } => {
                write!(f, "unsupported schema_version {found}; supported: {supported:?}")
            }
            Self::InvalidInput { message } => write!(f, "invalid input: {message}"),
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
    let value: serde_json::Value =
        serde_json::from_str(json).map_err(|e| ResolveError::InvalidInput {
            message: e.to_string(),
        })?;
    let found = value.get("schema_version").cloned().ok_or_else(|| {
        ResolveError::InvalidInput {
            message: "missing schema_version".to_string(),
        }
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

/// Resolve one session.
///
/// P0: validates the schema version, then returns a typed
/// `not_implemented` output with empty diagnostics. Selection, loads and
/// the volume ledger arrive in P1/P2 (issue #80).
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] when the input document was
/// built by hand with an unknown version (parsed documents are already
/// checked by [`parse_input`]).
pub fn resolve(input: &ResolverInput) -> Result<ResolverOutput, ResolveError> {
    if input.schema_version != SUPPORTED_SCHEMA_VERSION {
        return Err(ResolveError::UnsupportedSchemaVersion {
            found: serde_json::json!(input.schema_version),
            supported: vec![SUPPORTED_SCHEMA_VERSION],
        });
    }
    Ok(ResolverOutput::NotImplemented {
        schema_version: SUPPORTED_SCHEMA_VERSION,
        phase: "P1".to_string(),
        message: "P0 schema only: selection, loads and volume ledger are not implemented yet"
            .to_string(),
        diagnostics: output::Diagnostics::empty(),
        warnings: Vec::new(),
    })
}

/// Convenience for shells: JSON text in, output-or-error document out.
///
/// # Errors
/// Returns the typed [`ErrorDocument`] the shell should emit.
pub fn run_json(json: &str) -> Result<ResolverOutput, ErrorDocument> {
    let input = parse_input(json).map_err(ErrorDocument::from)?;
    resolve(&input).map_err(ErrorDocument::from)
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::*;
    use crate::output::*;
    use std::collections::BTreeMap;

    const FIXTURE_INPUT: &str = include_str!("../../fixtures/session-input.json");
    const FIXTURE_OUTPUT: &str =
        include_str!("../../fixtures/session-output-not-implemented.json");
    const INPUT_SCHEMA: &str = include_str!("../../schema/resolver-input.schema.json");
    const OUTPUT_SCHEMA: &str = include_str!("../../schema/resolver-output.schema.json");

    fn minimal_input() -> ResolverInput {
        ResolverInput {
            schema_version: SUPPORTED_SCHEMA_VERSION,
            session: Session {
                date: "2027-01-04".to_string(),
                session_type: "squat".to_string(),
            },
            slots: vec![SlotInput {
                id: "squat_main".to_string(),
                role: Role::Main,
                essential: true,
                scheme: Scheme {
                    sets: 3,
                    reps_low: 3,
                    reps_high: 5,
                    rir_low: Some(2),
                    rir_high: Some(3),
                    rest_seconds: Some(180),
                    load_source: LoadSource::E1rm,
                    power: false,
                    quality_stop: None,
                },
                permitted_patterns: vec!["squat".to_string()],
                previous_exercise_id: None,
                candidates: vec![Candidate {
                    exercise_id: "synthetic_squat".to_string(),
                    pattern: Some("squat".to_string()),
                    family: Some("squat".to_string()),
                    volume_group: Some("squat".to_string()),
                    primary_muscles: vec!["quadriceps".to_string()],
                    main_lift: true,
                    primary_compound: true,
                    loadable: true,
                    time_based: false,
                    spinal_cost: Some(0.5),
                    selection_tax: Some(SelectionTax {
                        axial: 2,
                        systemic: 2,
                        skill: 2,
                        rom: 2,
                    }),
                    demands: BTreeMap::from([(
                        "axial_spinal".to_string(),
                        DemandLevel::High,
                    )]),
                    dwell_count: 1,
                    last_choice_date: Some("2026-12-28".to_string()),
                    suitability: Some(Suitability {
                        can_do: true,
                        will_do: true,
                        feels_bad: false,
                    }),
                    vetoed: false,
                    veto_reason: None,
                    injury_excluded: false,
                    pattern_disabled: false,
                    e1rm_basis: Some(E1rmBasis {
                        kg: 140.0,
                        quality: "ok".to_string(),
                        age_days: Some(7),
                        selector: "best_usable".to_string(),
                    }),
                    load_increment_kg: Some(2.5),
                    equipment: None,
                }],
            }],
            choose_one_groups: Vec::new(),
            constraints: Constraints {
                required_patterns: vec!["squat".to_string()],
                spinal: SpinalConstraint {
                    cap: 6.0,
                    spent: 1.0,
                },
                volume: VolumeConstraint {
                    groups: vec![VolumeGroupConstraint {
                        group: "squat".to_string(),
                        target_sets: 7.5,
                        done_sets: 3.0,
                    }],
                    band_low_total_sets: 60.8,
                    band_high_total_sets: 74.2,
                    tolerance: 0.10,
                    band_min_sets: 1.0,
                },
                time_target_minutes: Some(90),
                top_set: TopSetConstraint {
                    intent: TopSetIntent::Preferred,
                    backoff_percent: 0.85,
                    fallback_above_rir: 2,
                },
            },
            settings: Settings {
                dwell: DwellSettings {
                    target: 7,
                    tau: 0.5,
                    probability: 0.10,
                    seed: None,
                },
                node_budget: 200_000,
                role_quality_criteria: RoleQualityCriteria {
                    main: vec!["specificity".to_string()],
                    secondary: vec!["complementarity".to_string()],
                    accessory: vec!["coverage".to_string()],
                },
                eligibility: EligibilitySettings {
                    require_can_do: false,
                    unrated_mode: UnratedMode::Confirm,
                    will_do_blocks: true,
                    feels_bad_blocks: true,
                },
                injury_preference: InjuryPreferenceSettings {
                    enabled: true,
                    active_regions: Vec::new(),
                    level_values: BTreeMap::new(),
                    region_weights: BTreeMap::new(),
                },
                warmup: WarmupSettings {
                    enabled: true,
                    percents: vec![0.5, 0.7, 0.85],
                    reps: vec![5, 3, 2],
                    bar_kg: 20.0,
                    bar_reps: 10,
                    apply_to_essential: true,
                },
                time: TimeSettings {
                    set_seconds: 30.0,
                    warmup_estimate_minutes: 5.0,
                },
            },
        }
    }

    #[test]
    fn input_round_trips_through_json() {
        let input = minimal_input();
        let json = serde_json::to_string(&input).unwrap();
        let back = parse_input(&json).unwrap();
        assert_eq!(input, back);
    }

    #[test]
    fn optional_seed_round_trips_and_defaults_absent() {
        let mut input = minimal_input();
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
    fn unknown_fields_are_rejected() {
        let mut value = serde_json::to_value(minimal_input()).unwrap();
        value["surprise"] = serde_json::json!(true);
        let err = parse_input(&value.to_string()).unwrap_err();
        assert_eq!(err.code(), "invalid_input");
    }

    #[test]
    fn resolve_returns_typed_not_implemented_with_empty_diagnostics() {
        let output = resolve(&minimal_input()).unwrap();
        match output {
            ResolverOutput::NotImplemented {
                schema_version,
                diagnostics,
                warnings,
                ..
            } => {
                assert_eq!(schema_version, SUPPORTED_SCHEMA_VERSION);
                assert!(diagnostics.is_empty());
                assert!(warnings.is_empty());
            }
            other => panic!("unexpected output: {other:?}"),
        }
    }

    #[test]
    fn resolve_rejects_hand_built_unknown_version() {
        let mut input = minimal_input();
        input.schema_version = 2;
        assert_eq!(
            resolve(&input).unwrap_err().code(),
            "unsupported_schema_version"
        );
    }

    #[test]
    fn resolved_and_infeasible_outputs_round_trip() {
        let resolved = ResolverOutput::Resolved {
            schema_version: SUPPORTED_SCHEMA_VERSION,
            assignment: vec![SlotAssignment {
                slot_id: "squat_main".to_string(),
                exercise_id: "synthetic_squat".to_string(),
                sets: 3,
                reps_low: 3,
                reps_high: 5,
                rir_low: Some(2),
                rir_high: Some(3),
                load_kg: Some(112.5),
                load_unknown_reason: None,
                warmups: vec![WarmupSet {
                    load_kg: Some(55.0),
                    reps: 5,
                }],
                top_set: Some(TopSetBlock {
                    status: TopSetStatus::Applied,
                    reason: None,
                    top_set: Some(SetGroup {
                        sets: 1,
                        reps_low: 3,
                        reps_high: 5,
                        rir: Some(1),
                        load_kg: Some(120.0),
                    }),
                    back_offs: vec![SetGroup {
                        sets: 2,
                        reps_low: 3,
                        reps_high: 5,
                        rir: Some(2),
                        load_kg: Some(102.5),
                    }],
                }),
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
            }],
            time_estimate_minutes: 62.5,
            diagnostics: Diagnostics {
                exclusions: vec![Exclusion {
                    slot_id: "squat_main".to_string(),
                    exercise_id: "synthetic_other".to_string(),
                    reason: ExclusionReason::CannotDo,
                    detail: None,
                }],
                dwell_ordering: vec![DwellOrdering {
                    slot_id: "squat_main".to_string(),
                    ordered_exercise_ids: vec!["synthetic_squat".to_string()],
                    seed_used: Some(42),
                    all_at_cap: false,
                }],
                search: SearchStats {
                    nodes_visited: 12,
                    assignments_evaluated: 3,
                    node_budget: 200_000,
                    budget_bound: false,
                    exhaustive: true,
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
                }),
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
    fn synthetic_fixture_parses_and_resolves_to_fixture_output() {
        let input = parse_input(FIXTURE_INPUT).unwrap();
        assert_eq!(input.schema_version, SUPPORTED_SCHEMA_VERSION);
        assert!(!input.slots.is_empty());
        assert!(!input.choose_one_groups.is_empty());
        let output = resolve(&input).unwrap();
        let expected: ResolverOutput = serde_json::from_str(FIXTURE_OUTPUT).unwrap();
        assert_eq!(output, expected);
    }

    /// Hand-written JSON schemas stay in sync with the Rust types at the
    /// level P0 can check cheaply: both parse, name the same required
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
            ["schema_version", "session", "slots", "constraints", "settings"]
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
            "family",
            "spinal_cost",
            "selection_tax",
            "demands",
            "dwell_count",
            "last_choice_date",
            "suitability",
            "vetoed",
            "injury_excluded",
            "pattern_disabled",
            "e1rm_basis",
            "load_increment_kg",
            "equipment",
        ] {
            assert!(candidate_props.contains_key(field), "candidate missing {field}");
        }

        let output_schema: serde_json::Value = serde_json::from_str(OUTPUT_SCHEMA).unwrap();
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
        assert_eq!(statuses, ["resolved", "infeasible", "not_implemented"]);
    }
}

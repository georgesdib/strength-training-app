//! Property tests as spec (issue #80 acceptance): never chooses
//! outside the pool, hard constraints never violated, choose-one
//! exactly-one, missing-data neutrality, seeded reproducibility.
//!
//! Inputs are generated synthetic documents: small pools over a few
//! patterns, random hard-exclusion facts, dwell counts, spinal costs
//! (including unknown), suitability (including unrated), required
//! patterns, caps and an optional choose-one group. The seed is
//! always pinned so failures reproduce.

#![allow(clippy::pedantic)]

use std::collections::BTreeMap;

use proptest::prelude::*;
use resolver_core::input::*;
use resolver_core::output::{AccessoryOnlyStatus, InfeasibleConstraint, ResolverOutput};
use resolver_core::{resolve, WorkingRir, SUPPORTED_SCHEMA_VERSION};

/// A working RIR literal for tests (0..=5; the warm-up sentinel
/// cannot be stated as a target).
fn rir(value: u32) -> WorkingRir {
    WorkingRir::new(value).expect("test RIR literal must be a working RIR (0..=5)")
}

/// Role-quality settings with the values of `resolver-role-quality.v1.yaml`
/// (the exporter supplies these in production; tests supply them here).
#[allow(clippy::too_many_lines)]
fn role_quality_settings() -> RoleQualitySettings {
    fn scale(classes: &[(&str, i32)], missing: i32) -> ClassScale {
        ClassScale {
            classes: classes
                .iter()
                .map(|(name, value)| ((*name).to_string(), *value))
                .collect(),
            missing,
            tolerance: None,
        }
    }
    fn volume_scale() -> ClassScale {
        ClassScale {
            tolerance: Some(0.15),
            ..scale(
                &[("fills_deficit", 3), ("within_target", 2), ("redundant", 1)],
                2,
            )
        }
    }
    RoleQualitySettings {
        role_priority: vec![
            "main".to_string(),
            "secondary".to_string(),
            "accessory".to_string(),
        ],
        criteria: RoleQualityCriteria {
            main: vec![
                "specificity".to_string(),
                "exposure".to_string(),
                "suitability".to_string(),
            ],
            secondary: vec![
                "complementarity".to_string(),
                "volume_usefulness".to_string(),
                "redundancy".to_string(),
            ],
            accessory: vec![
                "coverage".to_string(),
                "productive_volume".to_string(),
                "stimulus_to_fatigue".to_string(),
            ],
        },
        specificity: scale(
            &[
                ("same_lift", 3),
                ("same_pattern", 1),
                ("other_permitted_pattern", 0),
            ],
            2,
        ),
        exposure: ExposureSettings {
            heavy_band: 0.80,
            e1rm_full_days: 14,
            e1rm_partial_days: 45,
            full: 2,
            partial: 1,
            below_band: 0,
            missing: 1,
        },
        suitability: SuitabilityClasses {
            explicit_positive: 3,
            unrated: 2,
            eligible_with_caution: 1,
        },
        complementarity: scale(&[("same_pattern", 1), ("complementary", 3)], 2),
        volume_usefulness: volume_scale(),
        redundancy: scale(
            &[
                ("duplicate", 1),
                ("partial_overlap", 2),
                ("complementary", 3),
            ],
            2,
        ),
        coverage: scale(&[("uncovered", 3), ("covered", 1)], 2),
        productive_volume: volume_scale(),
        stimulus_to_fatigue: scale(
            &[
                ("high_low", 4),
                ("high_moderate", 3),
                ("moderate_low", 3),
                ("high_high", 2),
                ("moderate_moderate", 2),
                ("low_low", 2),
                ("moderate_high", 1),
                ("low_moderate", 1),
                ("low_high", 0),
            ],
            2,
        ),
        tax_mandatory_axes: TaxMandatoryAxes {
            essential: vec![
                "axial".to_string(),
                "systemic".to_string(),
                "skill".to_string(),
            ],
            accessory: vec!["axial".to_string(), "skill".to_string()],
        },
    }
}

fn under_mev_disabled() -> UnderMevInput {
    UnderMevInput {
        enabled: false,
        add_sets: 1,
        allow_main_top_up: false,
        groups: Vec::new(),
    }
}

fn load_adjustment_settings() -> LoadAdjustmentSettings {
    LoadAdjustmentSettings {
        factor_bands: vec![
            FactorBand {
                min_score: 0.80,
                factor: 1.00,
                rir_bump: 0,
            },
            FactorBand {
                min_score: 0.60,
                factor: 0.95,
                rir_bump: 1,
            },
            FactorBand {
                min_score: 0.40,
                factor: 0.90,
                rir_bump: 1,
            },
            FactorBand {
                min_score: 0.00,
                factor: 0.85,
                rir_bump: 2,
            },
        ],
        rir_cap: rir(4),
        lift_weights: BTreeMap::from([
            ("e1rm".to_string(), 0.20),
            ("rir".to_string(), 0.15),
            ("vbt".to_string(), 0.15),
        ]),
        lift_trigger_threshold: -0.15,
        lift_corroborating: vec!["e1rm".to_string(), "vbt".to_string()],
        lift_rir_reference: 2.0,
        lift_e1rm_tolerance: 0.10,
        lift_velocity_tolerance: 0.10,
        lift_prior_window_days: 28,
    }
}

fn deload_neutral() -> DeloadInput {
    // Presentation none (schema v23): the generated document
    // derives no deload state.
    DeloadInput {
        frozen_decision: None,
        load_only: false,
        config: DeloadConfigFacts {
            set_reduction: 1,
            minimum_sets: 2,
            include_essential: true,
            load_multiplier: 0.90,
            rir_add: 1,
            primary_rir_cap: rir(4),
        },
        policy: DeloadPolicy {
            enabled: true,
            scheduled: ScheduledDeloadPolicy {
                enabled: true,
                every_weeks: 6,
            },
            reactive: ReactiveDeloadPolicy {
                enabled: true,
                consecutive_weeks: 2,
                consecutive_flares: 2,
                local: LocalDeloadPolicy {
                    enabled: true,
                    scope: LocalDeloadScope::Attributed,
                    lookback_days: 21,
                    scope_confidences: vec![
                        AttributionConfidence::Likely,
                        AttributionConfidence::Strong,
                    ],
                },
            },
        },
        schedule: DeloadSchedule {
            presentation: DeloadPresentation::None,
            issuance_id: None,
            pending_owner_decision: None,
            pending_event_id: None,
            breaks: Vec::new(),
            postponements: Vec::new(),
            decisions: Vec::new(),
        },
        derived: None,
    }
}

fn trim_facts(cap: f64, patterns: &[&str]) -> TrimFacts {
    // Cap and band factors state the same spinal policy as the
    // constraint (schema v22: one derivation, two readers).
    TrimFacts {
        exposure: ExposureTrimFacts {
            enabled: false,
            signal: resolver_core::input::ExposureSignal::Unknown,
            ratio: None,
            abstain: Vec::new(),
            groups: Vec::new(),
            max_sets_per_session: 2,
            max_sets_per_item: 1,
            floor_sets: 1,
        },
        mrv: MrvTrimFacts {
            enabled: true,
            groups: patterns
                .iter()
                .map(|pattern| MrvGroupFact {
                    group: (*pattern).to_string(),
                    mrv: 12,
                    prior_sets: 0,
                })
                .collect(),
        },
        spinal: SpinalTrimFacts {
            week: "2027-W01".to_string(),
            cap,
            prior_cost: 0.0,
            prior_mix: Vec::new(),
            set_factors: vec![BandFactor {
                max: 1000.0,
                factor: 1.0,
            }],
            intensity_factors: vec![BandFactor {
                max: 10.0,
                factor: 1.0,
            }],
        },
    }
}

/// Raw volume block for the generated document (schema v22):
/// the four patterns are the ledger and landmark groups, targets sum
/// to 25 so tolerance 0.6 derives the stated 10..40 band, and
/// the projection covers every candidate plus the synthetic
/// done/spinal-prior exercises the continuity rows name. The
/// generated spent value travels as that prior exercise's base
/// cost, so the core derives the spent the assertions read.
fn volume_for(slots: &[SlotInput], spent: f64) -> VolumeInput {
    let projection = |pattern: Option<&str>, spinal_cost: Option<f64>| ExerciseProjection {
        label: pattern.unwrap_or("synthetic").to_string(),
        pattern: pattern.map(str::to_string),
        volume_target_key: pattern.map(str::to_string),
        primary_muscles: Vec::new(),
        taxonomy_flags: Vec::new(),
        high_fatigue_spinal: spinal_cost.is_some(),
        spinal_cost,
    };
    let mut exercise_projection: BTreeMap<String, ExerciseProjection> = slots
        .iter()
        .flat_map(|slot| &slot.candidates)
        .map(|candidate| {
            (
                candidate.exercise_id.clone(),
                projection(candidate.pattern.as_deref(), None),
            )
        })
        .collect();
    for pattern in PATTERNS {
        exercise_projection.insert(format!("done_{pattern}"), projection(Some(pattern), None));
    }
    exercise_projection.insert("spinal_prior".to_string(), projection(None, Some(spent)));
    let targets: Vec<GroupSets> = PATTERNS
        .iter()
        .map(|pattern| GroupSets {
            group: pattern.to_string(),
            sets: 6.25,
        })
        .collect();
    let landmarks: Vec<LandmarkPolicy> = PATTERNS
        .iter()
        .map(|pattern| LandmarkPolicy {
            group: pattern.to_string(),
            mev: 6.0,
            mav_low: 8.0,
            mav_high: 12.0,
            mrv: 12.0,
        })
        .collect();
    VolumeInput {
        breaks: Vec::new(),
        deload_applied_dates: Vec::new(),
        exemptions: Vec::new(),
        exercise_projection,
        policy: VolumePolicy {
            volume: VolumeLedgerPolicy {
                window_weeks: 4,
                ledger_coverage: LedgerCoverage::Unknown,
                set_accounting: SetAccounting::Hard,
                indirect_by_group: Vec::new(),
                landmarks,
                under_mev_weeks: 3,
                pattern_volume_keys: PATTERNS
                    .iter()
                    .map(|pattern| (pattern.to_string(), pattern.to_string()))
                    .collect(),
            },
            budget: BudgetPolicy {
                weekly_target: targets.clone(),
                weekly_target_effective: targets,
                set_accounting: SetAccounting::Hard,
                indirect_by_group: Vec::new(),
            },
            exposure: ExposurePolicy {
                acute_days: 7,
                chronic_days: 28,
                effort_max_rir: 4,
                min_sessions: 8,
                min_coverage: 0.80,
                high_ratio: 1.3,
                low_ratio: 0.7,
                gap_days: 10,
            },
            spinal: SpinalPolicy {
                costs: BTreeMap::new(),
                excluded_patterns: Vec::new(),
            },
        },
    }
}

fn session_fit_facts() -> SessionFitFacts {
    SessionFitFacts {
        technique: TechniqueFacts {
            requested: false,
            include_main: true,
            patterns: None,
            pattern_note: serde_json::Value::Null,
            load_multiplier: 0.90,
            rir_floor: rir(3),
            rir_cap: rir(4),
        },
        minimum: MinimumFacts {
            requested: false,
            target_minutes: None,
            include_main: false,
            accessories_only: false,
        },
        accessory_fallback_enabled: true,
        time_fit: TimeFitFacts {
            enabled: true,
            target_minutes: 90,
        },
        config: SessionFitConfig {
            targets_minutes: vec![30, 45, 60],
            default_target_minutes: 45,
            accessory_floor_sets: 1,
            main_lift_floor_sets: 2,
            set_seconds: 30,
            warmup_set_seconds: 30,
            pattern_history_days: 84,
            accessory_max_sets: 4,
        },
        protect_top_set: true,
        illness_recovery: None,
        e1rm_window_days: 90,
    }
}

fn calendar_input() -> CalendarInput {
    CalendarInput {
        block_start_date: None,
        last_session_date: None,
        session_dates: Vec::new(),
        measured_override_dates: Vec::new(),
        break_intervals: Vec::new(),
        competition_date: None,
        long_gap_days: 56,
    }
}

fn undulation_disabled() -> UndulationInput {
    UndulationInput {
        enabled: false,
        cycle_weeks: 0,
        weeks: Vec::new(),
        schemes: BTreeMap::new(),
        main_only_schemes: Vec::new(),
        fallback_main: "strength".to_string(),
        fallback_accessory: "accessory".to_string(),
        maximal_hinge_scheme: "maximal".to_string(),
        maximal_hinge_allowed: false,
        maximal_hinge_exercise_ids: Vec::new(),
        hinge_warning_patterns: Vec::new(),
    }
}

fn competition_settings() -> CompetitionSettings {
    CompetitionSettings {
        override_enabled: true,
        peak_weeks: 4,
        taper_days: 7,
    }
}

fn modifier_inputs() -> ModifierInputs {
    fn band() -> ContinuityBandEstimate {
        ContinuityBandEstimate {
            status: ContinuityBandStatus::Insufficient,
            factor: None,
            n: 0,
            median: None,
            ci_low: None,
            ci_high: None,
            reason: "insufficient; fixed rule kept".to_string(),
        }
    }
    ModifierInputs {
        flare: Some(resolver_core::input::FlareReading {
            level: 0,
            severity: resolver_core::input::FlareSeverity::None,
        }),
        continuity_calibration: ContinuityCalibration {
            bands: ContinuityBands {
                short: band(),
                medium: band(),
                long: band(),
            },
            n_total: 0,
            confidence: 0.95,
            enabled: true,
            apply: true,
            min_returns_per_band: 5,
            min_total_returns: 12,
            max_ci_width: 0.15,
            factor_floor: 0.85,
            allow_relax_fixed: true,
        },
    }
}
fn modifier_settings() -> ModifierSettings {
    ModifierSettings {
        flare_load_multiplier: 0.90,
        flare_rir_floor: rir(3),
        mild_flare_rir_floor: rir(2),
        continuity_short_gap_days: 14,
        continuity_medium_gap_days: 28,
        continuity_long_gap_days: 56,
        continuity_medium_multiplier: 0.95,
        continuity_long_multiplier: 0.90,
        continuity_rir_bump: 1,
        continuity_anchor_max_excess: 0.0,
        min_factor: 0.75,
        max_factor: 1.0,
        automatic_load_stack_floor: 0.8,
    }
}

proptest! {
    /// P2: rounding is always down and load never exceeds Epley-implied.
    #[test]
    fn load_rounding_down_and_bounded(e1rm in 20.0f64..400.0, reps in 1u32..15, rir_value in 0u32..6, inc in prop::sample::select(vec![0.5f64, 1.0, 2.5, 5.0])) {
        let raw = resolver_core::loads::epley_load(e1rm, reps, rir(rir_value));
        let rounded = resolver_core::loads::round_down(raw, inc);
        prop_assert!(rounded <= raw + 1e-9);
        prop_assert!(raw - rounded < inc + 1e-9);
        prop_assert!(rounded <= e1rm);
    }
    /// P2: warm-up ramps ascend and stay below working load.
    #[test]
    fn warmup_ascending_below_working(working in 30.0f64..300.0) {
        let doc = document_single_slot();
        let slot = &doc.slots[0];
        let cand = &slot.candidates[0];
        let rungs = resolver_core::warmup::ramp(slot, cand, Some(working), &doc.settings.warmup);
        let loads: Vec<f64> = rungs.iter().filter_map(|r| r.load_kg).collect();
        prop_assert!(loads.windows(2).all(|w| w[0] < w[1]));
        prop_assert!(loads.iter().all(|l| *l < working));
    }
}

const PATTERNS: [&str; 4] = ["squat", "hinge", "horizontal_push", "core"];

fn candidate(
    exercise_id: String,
    pattern: &str,
    flags: (bool, bool, bool, bool, bool, bool),
    dwell_count: u32,
    spinal: Option<f64>,
    rated: bool,
) -> Candidate {
    let (vetoed, injury_excluded, pattern_disabled, can_do, will_do, feels_bad) = flags;
    Candidate {
        exercise_id,
        pattern: Some(pattern.to_string()),
        volume_target_key: Some(pattern.to_string()),
        primary_muscles: vec![format!("{pattern}_muscle")],
        main_lift: false,
        primary_compound: false,
        loadable: true,
        time_based: false,
        spinal_cost: spinal,
        selection_tax: Some(SelectionTax {
            axial: 1,
            systemic: 1,
            skill: 1,
            rom: 1,
        }),
        demands: BTreeMap::new(),
        dwell_count,
        taxonomy_flags: Vec::new(),
        last_choice_date: None,
        suitability: rated.then_some(Suitability {
            can_do,
            will_do,
            feels_bad,
        }),
        vetoed,
        veto_reason: None,
        injury_excluded,
        pattern_disabled,
        e1rm_basis: None,
        load_increment_kg: Some(2.5),
        stimulus_rating: Some(2),
        exposure: None,
        top_set_would_apply: None,
        top_set_lift_ineligible: false,
        injury_regions: Vec::new(),
        continuity: None,
        load_adjustment: CandidateLoadAdjustment::default(),
        back_flare_policy: BackFlarePolicy::None,
        bodyweight: false,
        decay_factor: 1.0,
        load_fact: LoadFact {
            kind: LoadFactKind::Unknown,
            base_load_kg: None,
            prior_load_kg: None,
            decision: None,
            evidence_ref: None,
            unknown_reason: Some(LoadUnknownReason::NoE1rmBasis),
        },
        direct_erector: false,
        rir_window: None,
        rounding_increment_kg: 2.5,
    }
}

type CandidateSpec = (
    usize, // pattern index
    (bool, bool, bool, bool, bool, bool),
    u32,        // dwell count
    Option<u8>, // spinal cost code
    bool,       // rated
);

fn candidate_spec() -> impl Strategy<Value = CandidateSpec> {
    (
        0..PATTERNS.len(),
        any::<(bool, bool, bool, bool, bool, bool)>(),
        0..9_u32,
        prop::option::of(0..4_u8),
        any::<bool>(),
    )
}

/// Translate the generated hard-exclusion spec into the raw
/// safety rows the core derives from (schema v19): ratings
/// become suitability rows, vetoes hard-exclude constraint
/// records, injury exclusions an active synthetic region
/// direct-linking those exercises, and a disabled spec flag
/// disables its whole pattern (pattern disablement is
/// pattern-level, never per-candidate). The candidate spec
/// fields stay as the assertion oracle.
/// Translate the generated dwell spec into adapter-supplied dwell
/// counters (schema v22) and synthetic candidate days for the
/// last-used date. No set rows: basis/load/lift facts read
/// unknown/neutral, as the generated candidates state.
fn history_for(slots: &[SlotInput]) -> HistoryInput {
    // Continuity rows (schema v22): three done sets per pattern
    // on Monday 2027-01-04 and one spinal-prior set, so the
    // derived done counts and spent match the generated oracle.
    let mut continuity_sets: Vec<HistorySet> = Vec::new();
    let mut next_id = 1_u64;
    for pattern in PATTERNS {
        for _ in 0..3 {
            continuity_sets.push(HistorySet {
                set_id: next_id,
                session_id: "done".to_string(),
                exercise_id: format!("done_{pattern}"),
                date: "2027-01-04".to_string(),
                load_kg: Some(100.0),
                load_basis: Some("external".to_string()),
                reps: Some(5.0),
                rir: Some(2.0),
                is_working_set: true,
                flags: Vec::new(),
                velocity_mps: None,
            });
            next_id += 1;
        }
    }
    continuity_sets.push(HistorySet {
        set_id: next_id,
        session_id: "prior".to_string(),
        exercise_id: "spinal_prior".to_string(),
        date: "2027-01-04".to_string(),
        load_kg: Some(0.0),
        load_basis: Some("external".to_string()),
        reps: Some(5.0),
        rir: Some(2.0),
        is_working_set: true,
        flags: Vec::new(),
        velocity_mps: None,
    });
    let mut candidate_days = BTreeMap::new();
    let mut dwell_counts = BTreeMap::new();
    let mut equivalents = BTreeMap::new();
    let mut e1rm_applicable = BTreeMap::new();
    let mut family_by_exercise = BTreeMap::new();
    let mut target_rir_by_exercise = BTreeMap::new();
    let mut rep_range_top_by_exercise = BTreeMap::new();
    for candidate in slots.iter().flat_map(|slot| &slot.candidates) {
        let days: Vec<String> = (0..candidate.dwell_count)
            .map(|offset| format!("2026-12-{:02}", 31 - offset))
            .collect();
        candidate_days.insert(candidate.exercise_id.clone(), days);
        dwell_counts.insert(candidate.exercise_id.clone(), candidate.dwell_count);
        equivalents.insert(candidate.exercise_id.clone(), Vec::new());
        e1rm_applicable.insert(candidate.exercise_id.clone(), true);
        family_by_exercise.insert(candidate.exercise_id.clone(), None);
        target_rir_by_exercise.insert(
            candidate.exercise_id.clone(),
            RirWindow {
                min: rir(2),
                max: rir(3),
            },
        );
        rep_range_top_by_exercise.insert(candidate.exercise_id.clone(), None);
    }
    HistoryInput {
        candidate_days,
        dwell_counts,
        equivalents,
        e1rm_applicable,
        e1rm_sets: Vec::new(),
        load_sets: Vec::new(),
        lift_sets: Vec::new(),
        vbt_sets: Vec::new(),
        continuity_sets,
        overrides: Vec::new(),
        withdrawals: Vec::new(),
        e1rm_policy: E1rmPolicy {
            plausibility: resolver_core::input::PlausibilityPolicy {
                enabled: true,
                reference_days: 28,
                min_sets: 4,
                max_above_reference: 0.05,
            },
            window_days: 84,
            robust_window_days: 28,
            source: E1rmSelector::BestUsable,
            max_reliable_reps: 10,
            max_usable_reps: 20,
            decay: DecayPolicy {
                apply: true,
                grace_days: 21.0,
                weekly_decay: 0.01,
                max_decay: 0.10,
            },
        },
        progression_policy: ProgressionPolicy {
            min_rir_at_top: 1,
            window_sessions: 2,
            scoped_exercise_ids: Vec::new(),
            rep_range_top_by_exercise,
        },
        lift_policy: LiftPolicy { enabled: true },
        vbt_policy: VbtPolicy {
            window_days: 84,
            reps_min: 1,
            reps_max: 8,
            fit_rir_low: WorkingRir::ZERO,
            fit_rir_high: rir(4),
            min_sets_lift: 12,
            min_sessions_lift: 3,
            min_sets_family: 24,
            min_distinct_loads: 3,
            min_load_span: 0.10,
            min_load_fraction: 0.60,
            outlier_k: 4.0,
            outlier_min_group: 5,
            outlier_passes: 2,
            pooled_min_sets_per_rep: 3,
            min_distinct_reps: 2,
            family_by_exercise,
            target_rir_by_exercise,
            unreliable_exercises: Vec::new(),
        },
        continuity_policy: ContinuityPolicy {
            enabled: true,
            apply: true,
            max_gap_days: 365,
            min_returns_per_band: 5,
            min_total_returns: 12,
            confidence: 0.95,
            bootstrap_samples: 1000,
            seed: 20_261_020,
            max_ci_width: 0.15,
            min_ratio: 0.50,
            max_ratio: 1.50,
            factor_floor: 0.85,
            allow_relax_fixed: true,
        },
    }
}

fn safety_for(slots: &[SlotInput]) -> SafetyInput {
    fn link(exercises: Vec<String>) -> ExerciseLink {
        ExerciseLink {
            patterns: Vec::new(),
            muscles: Vec::new(),
            flags: Vec::new(),
            exercises,
        }
    }
    let mut suitability_rows = Vec::new();
    let mut constraint_rows = Vec::new();
    let mut injured: Vec<String> = Vec::new();
    let mut disabled: Vec<&str> = Vec::new();
    for candidate in slots.iter().flat_map(|slot| &slot.candidates) {
        if let Some(rating) = candidate.suitability {
            suitability_rows.push(SuitabilityRow {
                exercise_id: candidate.exercise_id.clone(),
                rated_on: "2027-01-01".to_string(),
                can_do: Some(rating.can_do),
                will_do: Some(rating.will_do),
                feels_bad: Some(rating.feels_bad),
            });
        }
        if candidate.vetoed {
            constraint_rows.push(ConstraintRow {
                constraint_id: constraint_rows.len() as u64 + 1,
                supersedes_constraint_id: None,
                retired: false,
                kind: "synthetic".to_string(),
                region: "synthetic".to_string(),
                severity: ConstraintSeverity::HardExclude,
                forbidden_exercises: vec![candidate.exercise_id.clone()],
                forbidden_patterns: Vec::new(),
                since: None,
                settled_on: None,
                recorded_on: "2027-01-01".to_string(),
            });
        }
        if candidate.injury_excluded {
            injured.push(candidate.exercise_id.clone());
        }
        if candidate.pattern_disabled {
            if let Some(pattern) = candidate.pattern.as_deref() {
                if !disabled.contains(&pattern) {
                    disabled.push(pattern);
                }
            }
        }
    }
    SafetyInput {
        athlete_state_recorded: false,
        symptom_rows: vec![
            SymptomRow {
                log_id: 1,
                region: "low_back".to_string(),
                logged_on: "2027-01-03".to_string(),
                recorded_on: "2027-01-03".to_string(),
                timing: "morning".to_string(),
                level: 0,
                attributed_session_id: None,
                attributed_exercise_id: None,
                attribution_confidence: None,
            },
            SymptomRow {
                log_id: 2,
                region: "synthetic".to_string(),
                logged_on: "2027-01-03".to_string(),
                recorded_on: "2027-01-03".to_string(),
                timing: "morning".to_string(),
                level: 2,
                attributed_session_id: None,
                attributed_exercise_id: None,
                attribution_confidence: None,
            },
        ],
        suitability_rows,
        constraint_rows,
        injury_regions: vec![
            InjuryRegionPolicy {
                region: "low_back".to_string(),
                label: "Low back".to_string(),
                signal_enabled: true,
                deload_enabled: true,
                attribution_scope_enabled: false,
                min_session_load: 4,
                max_entry_age_days: 14,
                direct: link(Vec::new()),
                indirect: link(Vec::new()),
                irritants: link(Vec::new()),
            },
            InjuryRegionPolicy {
                region: "synthetic".to_string(),
                label: "Synthetic".to_string(),
                signal_enabled: true,
                deload_enabled: true,
                attribution_scope_enabled: true,
                min_session_load: 4,
                max_entry_age_days: 14,
                direct: link(injured),
                indirect: link(Vec::new()),
                irritants: link(Vec::new()),
            },
        ],
        load_weights: LoadWeights {
            direct: 2,
            indirect: 1,
        },
        load_ceiling: LoadCeilingPolicy {
            direct: 0.5,
            indirect: 0.6,
        },
        flare_policy: FlarePolicy {
            back_region: "low_back".to_string(),
            mild_max_level: 1,
            full_min_level: 2,
            erector_sets: 2,
            erector_dose: DoseCeiling::Bodyweight,
        },
        suitability_defaults: Suitability {
            can_do: true,
            will_do: true,
            feels_bad: false,
        },
        patterns: PATTERNS
            .iter()
            .map(|pattern| {
                (
                    (*pattern).to_string(),
                    PatternPolicy {
                        enabled: !disabled.contains(pattern),
                        power: false,
                    },
                )
            })
            .collect(),
    }
}

fn document() -> impl Strategy<Value = ResolverInput> {
    (
        prop::collection::vec(
            (any::<bool>(), prop::collection::vec(candidate_spec(), 1..4)),
            1..5,
        ),
        any::<bool>(), // group last two slots when possible
        0..4_usize,    // required pattern count
        0..13_u32,     // spinal cap, half units
        0..7_u32,      // spinal spent, half units
        any::<u64>(),  // dwell seed
        any::<bool>(), // require can_do
    )
        .prop_map(
            |(
                slot_specs,
                group_last_two,
                required_count,
                cap_half,
                spent_half,
                seed,
                require_can_do,
            )| {
                let roles = [
                    Role::Main,
                    Role::Secondary,
                    Role::Accessory,
                    Role::Accessory,
                ];
                let slots: Vec<SlotInput> = slot_specs
                    .iter()
                    .enumerate()
                    .map(|(slot_index, (essential, specs))| {
                        let candidates: Vec<Candidate> = specs
                            .iter()
                            .enumerate()
                            .map(
                                |(candidate_index, (pattern, flags, dwell, spinal, rated))| {
                                    candidate(
                                        format!("ex_{slot_index}_{candidate_index}"),
                                        PATTERNS[*pattern],
                                        *flags,
                                        *dwell,
                                        spinal.map(|code| f64::from(code) * 0.5),
                                        *rated,
                                    )
                                },
                            )
                            .collect();
                        SlotInput {
                            group_shape: Vec::new(),
                            id: format!("slot_{slot_index}"),
                            role: roles[slot_index % roles.len()],
                            essential: *essential,
                            scheme: Scheme {
                                sets: 3,
                                reps_low: 5,
                                reps_high: 8,
                                rir_low: Some(rir(2)),
                                rir_high: Some(rir(3)),
                                rest_seconds: Some(90),
                                load_source: LoadSource::E1rm,
                                power: false,
                                quality_stop: None,
                            },
                            permitted_patterns: PATTERNS.iter().map(|p| p.to_string()).collect(),
                            allow_top_set: true,
                            flare_override: None,
                            dup: None,
                            previous_choice: None,
                            candidates,
                        }
                    })
                    .collect();
                let choose_one_groups = if group_last_two && slots.len() >= 2 {
                    vec![ChooseOneGroup {
                        id: "group".to_string(),
                        slot_ids: vec![
                            slots[slots.len() - 2].id.clone(),
                            slots[slots.len() - 1].id.clone(),
                        ],
                    }]
                } else {
                    Vec::new()
                };
                let safety = safety_for(&slots);
                let history = history_for(&slots);
                let volume = volume_for(&slots, f64::from(spent_half) * 0.5);
                ResolverInput {
                    schema_version: SUPPORTED_SCHEMA_VERSION,
                    session: Session {
                        date: "2027-01-06".to_string(),
                        session_type: "squat".to_string(),
                        hinge_day_by_type: BTreeMap::from([
                            ("squat".to_string(), false),
                            ("hinge".to_string(), true),
                            ("bench_squat".to_string(), false),
                            ("bench_hinge".to_string(), true),
                        ]),
                        hinge_day: false,
                    },
                    slots,
                    safety,
                    history,
                    volume,
                    choose_one_groups,
                    constraints: Constraints {
                        required_patterns: PATTERNS[..required_count]
                            .iter()
                            .map(|p| p.to_string())
                            .collect(),
                        spinal: SpinalConstraint {
                            cap: f64::from(cap_half) * 0.5,
                            spent: f64::from(spent_half) * 0.5,
                            set_factors: vec![resolver_core::input::BandFactor {
                                max: 1000.0,
                                factor: 1.0,
                            }],
                            intensity_factors: vec![resolver_core::input::BandFactor {
                                max: 10.0,
                                factor: 1.0,
                            }],
                        },
                        volume: VolumeConstraint {
                            groups: PATTERNS
                                .iter()
                                .map(|pattern| VolumeGroupConstraint {
                                    group: pattern.to_string(),
                                    target_sets: 6.2,
                                    done_sets: 3.0,
                                })
                                .collect(),
                            band_low_total_sets: 10.0,
                            band_high_total_sets: 40.0,
                            tolerance: 0.60,
                            band_min_sets: 1.0,
                        },
                        time_target_minutes: Some(90),
                        top_set: TopSetConstraint {
                            intent: TopSetIntent::Off,
                            backoff_percent: 0.85,
                            fallback_above_rir: rir(2),
                            max_absorbed_rir_bump: 1,
                            rir_by_scheme: BTreeMap::from([
                                ("maximal".to_string(), rir(1)),
                                ("strength".to_string(), rir(2)),
                            ]),
                            default_rir: rir(2),
                            top_rir: Some(rir(1)),
                            blockers: TopSetBlockers { taper: false },
                        },
                    },
                    modifiers: modifier_inputs(),
                    calendar: calendar_input(),
                    undulation: undulation_disabled(),
                    under_mev: under_mev_disabled(),
                    deload: deload_neutral(),
                    back_flare: None,
                    trims: trim_facts(f64::from(cap_half) * 0.5, &PATTERNS),
                    session_fit: session_fit_facts(),
                    settings: Settings {
                        dwell: DwellSettings {
                            target: 7,
                            tau: 0.5,
                            probability: 0.10,
                            exploration_floor: 0.10,
                            seed: Some(seed),
                        },
                        node_budget: 200_000,
                        role_quality: role_quality_settings(),
                        eligibility: EligibilitySettings {
                            require_can_do,
                            unrated_mode: UnratedMode::Confirm,
                            will_do_blocks: true,
                            feels_bad_blocks: true,
                        },
                        injury_preference: InjuryPreferenceSettings {
                            enabled: false,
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
                            warmup_set_seconds: 30.0,
                        },
                        modifiers: modifier_settings(),
                        competition: competition_settings(),
                        load_adjustment: load_adjustment_settings(),
                    },
                    accessory_shape: None,
                    resolved_accessory_shape: None,
                    resolved_undulation: None,
                    derived_vbt: None,
                    catalogue: None,
                }
            },
        )
}

/// Independent required-coverage check: backtracking assignment of
/// required patterns to distinct chosen slots.
fn covers_all(required: &[String], chosen_patterns: &[Option<String>]) -> bool {
    fn assign(required: &[String], chosen: &[Option<String>], used: &mut [bool]) -> bool {
        if required.is_empty() {
            return true;
        }
        for (index, pattern) in chosen.iter().enumerate() {
            if !used[index] && pattern.as_deref() == Some(required[0].as_str()) {
                used[index] = true;
                if assign(&required[1..], chosen, used) {
                    return true;
                }
                used[index] = false;
            }
        }
        false
    }
    assign(
        required,
        chosen_patterns,
        &mut vec![false; chosen_patterns.len()],
    )
}

proptest! {
    #[test]
    fn pool_containment_hard_constraints_and_choose_one(input in document()) {
        let output = resolve(&input).expect("generated document is valid");
        if let ResolverOutput::Resolved { assignment, diagnostics, warnings, .. } = &output {
            // Pool containment, no duplicate emitted slot.
            let mut emitted: Vec<&str> = Vec::new();
            let mut spinal_total = input.constraints.spinal.spent;
            let mut charged: Vec<&str> = Vec::new();
            let mut chosen_patterns: Vec<Option<String>> = Vec::new();
            for chosen in assignment {
                prop_assert!(!emitted.contains(&chosen.slot_id.as_str()));
                emitted.push(&chosen.slot_id);
                let slot = input.slots.iter().find(|s| s.id == chosen.slot_id)
                    .expect("emitted slot exists");
                let candidate = slot.candidates.iter()
                    .find(|c| c.exercise_id == chosen.exercise_id)
                    .expect("chosen exercise is in the slot pool");
                // Hard eligibility facts.
                prop_assert!(!candidate.vetoed);
                prop_assert!(!candidate.injury_excluded);
                prop_assert!(!candidate.pattern_disabled);
                prop_assert!(candidate.pattern.as_ref()
                    .is_some_and(|p| slot.permitted_patterns.contains(p)));
                if let Some(rating) = candidate.suitability {
                    prop_assert!(rating.can_do && rating.will_do && !rating.feels_bad);
                } else {
                    prop_assert!(!input.settings.eligibility.require_can_do);
                }
                // Dwell cap, unless the whole pool was at cap.
                let ordering = diagnostics.dwell_ordering.iter()
                    .find(|o| o.slot_id == slot.id).expect("dwell ordering recorded");
                if !ordering.all_at_cap {
                    // The adapter-supplied counter is used raw; the
                    // chosen candidate must be below the cap unless the
                    // whole pool was at the cap.
                    prop_assert!(candidate.dwell_count < input.settings.dwell.target);
                }
                // Spinal: known cost, per distinct exercise, within cap.
                if !charged.contains(&candidate.exercise_id.as_str()) {
                    charged.push(&candidate.exercise_id);
                    spinal_total += candidate.spinal_cost
                        .expect("chosen spinal cost is known, never assumed zero");
                }
                chosen_patterns.push(candidate.volume_target_key.clone());
            }
            prop_assert!(spinal_total <= input.constraints.spinal.cap + 1e-9);
            // Required patterns covered by distinct slots, unless
            // relaxed because no eligible candidate in the surviving
            // slots could cover them (or only omitted slots could).
            let relaxed = warnings.iter().any(|w| {
                w.code == "required_patterns_relaxed_omitted_slots"
                    || w.code == "required_patterns_relaxed_unavailable"
            });
            prop_assert!(
                covers_all(&input.constraints.required_patterns, &chosen_patterns) || relaxed
            );
            // Choose-one: exactly one alternative emitted, unless the
            // group was skipped as non-essential-empty (warning).
            for group in &input.choose_one_groups {
                let count = group.slot_ids.iter()
                    .filter(|id| emitted.contains(&id.as_str())).count();
                prop_assert!(count <= 1);
                if count == 0 {
                    let no_main = group.slot_ids.iter().all(|id| {
                        input.slots.iter().find(|s| &s.id == id).unwrap().role
                            != resolver_core::input::Role::Main
                    });
                    prop_assert!(no_main || diagnostics.accessory_only.applied);
                }
            }
            // Every non-grouped main slot is emitted unless the
            // accessory-only rescue applied (schema v15): then no
            // essential slot is emitted, the outcome names every
            // omitted essential slot, and the warning is present.
            // A non-main essential slot may otherwise be omitted
            // only with a warning.
            let rescue = &diagnostics.accessory_only;
            if rescue.applied {
                prop_assert!(matches!(
                    rescue.status,
                    AccessoryOnlyStatus::Applied | AccessoryOnlyStatus::Partial
                ));
                prop_assert!(warnings
                    .iter()
                    .any(|w| w.code == "accessory_only_fallback"));
                let essential_ids: Vec<&str> = input
                    .slots
                    .iter()
                    .filter(|slot| slot.essential)
                    .map(|slot| slot.id.as_str())
                    .collect();
                prop_assert_eq!(
                    rescue
                        .omitted_essential_slot_ids
                        .iter()
                        .map(|id| id.as_str())
                        .collect::<Vec<_>>(),
                    essential_ids
                );
                for slot in &input.slots {
                    if slot.essential {
                        prop_assert!(!emitted.contains(&slot.id.as_str()));
                    }
                }
            } else {
                prop_assert_eq!(rescue.status, AccessoryOnlyStatus::NotApplied);
                prop_assert!(!warnings
                    .iter()
                    .any(|w| w.code == "accessory_only_fallback"));
            }
            let grouped: Vec<&str> = input.choose_one_groups.iter()
                .flat_map(|g| g.slot_ids.iter().map(|s| s.as_str())).collect();
            for slot in &input.slots {
                if grouped.contains(&slot.id.as_str()) {
                    continue;
                }
                if slot.role == resolver_core::input::Role::Main && !rescue.applied {
                    prop_assert!(emitted.contains(&slot.id.as_str()));
                } else if slot.essential && !emitted.contains(&slot.id.as_str()) {
                    let warned = rescue.applied
                        || warnings.iter().any(|w| {
                            w.code == "slot_skipped_no_eligible_candidate"
                                && w.slot_id.as_deref() == Some(slot.id.as_str())
                        });
                    prop_assert!(warned);
                }
            }
            prop_assert!(diagnostics.search.exhaustive);
            prop_assert!(!diagnostics.search.budget_bound);
        }
    }

    #[test]
    fn seeded_mode_is_reproducible(input in document()) {
        let first = resolve(&input).expect("valid");
        let second = resolve(&input).expect("valid");
        prop_assert_eq!(first, second);
    }

    #[test]
    fn infeasibility_is_only_main_or_required(input in document()) {
        let output = resolve(&input).expect("valid");
        if let ResolverOutput::Infeasible {
            infeasibility,
            diagnostics,
            warnings,
            ..
        } = &output
        {
            // Accessory rescue attempted-and-infeasible is explicit:
            // outcome + warning, never a silent empty session.
            if diagnostics.accessory_only.applied {
                prop_assert_eq!(
                    diagnostics.accessory_only.status,
                    AccessoryOnlyStatus::Infeasible
                );
                prop_assert!(warnings
                    .iter()
                    .any(|w| w.code == "accessory_only_fallback"));
            }
            match infeasibility.constraint {
                InfeasibleConstraint::NoEligibleCandidate => {
                    let slot_id = infeasibility.slot_id.as_ref().expect("slot named");
                    // The named unit is a main slot, or a choose-one
                    // group containing a main slot (rescue trigger).
                    let main_slot = input.slots.iter().any(|s| {
                        &s.id == slot_id && s.role == resolver_core::input::Role::Main
                    });
                    let main_group = input.choose_one_groups.iter().any(|group| {
                        &group.id == slot_id
                            && group.slot_ids.iter().any(|id| {
                                input.slots.iter().find(|s| &s.id == id).unwrap().role
                                    == resolver_core::input::Role::Main
                            })
                    });
                    prop_assert!(main_slot || main_group);
                }
                InfeasibleConstraint::ChooseOneUnsatisfiable => {
                    let any_main = input.choose_one_groups.iter().any(|group| {
                        group.slot_ids.iter().any(|id| {
                            input.slots.iter().find(|s| &s.id == id).unwrap().role
                                == resolver_core::input::Role::Main
                        })
                    });
                    prop_assert!(any_main);
                }
                InfeasibleConstraint::RequiredPatternUncovered
                | InfeasibleConstraint::SpinalCap => {}
                other => prop_assert!(false, "unexpected infeasibility {other:?}"),
            }
        }
    }
}

proptest! {
    /// Missing data is neutral: with stimulus/tax/exposure/previous
    /// removed, the corresponding classes are exactly the neutral
    /// values, whatever the rated values would have been.
    #[test]
    fn missing_data_is_neutral(stimulus in 1..4_u8, tax in 1..4_u8, intensity in 0.5..1.0_f64) {
        let mut input = document_single_slot();
        let candidate = &mut input.slots[0].candidates[0];
        candidate.stimulus_rating = Some(stimulus);
        candidate.selection_tax = Some(SelectionTax { axial: tax, systemic: tax, skill: tax, rom: tax });
        candidate.exposure = Some(ExposureInputs {
            intensity: Some(intensity),
            e1rm_quality: Some(resolver_core::input::E1rmQuality::Ok),
            e1rm_age_days: Some(3),
        });
        candidate.suitability = None;
        input.safety.suitability_rows.clear();
        input.settings.eligibility.require_can_do = false;
        // Now remove the facts: classes must read neutral.
        let candidate = &mut input.slots[0].candidates[0];
        candidate.stimulus_rating = None;
        candidate.selection_tax = None;
        candidate.exposure = None;
        input.slots[0].previous_choice = None;

        let output = resolve(&input).expect("valid");
        let ResolverOutput::Resolved { diagnostics, .. } = output else {
            panic!("single eligible candidate must resolve");
        };
        let quality = diagnostics.quality_key.expect("quality key");
        let classes: BTreeMap<&str, i32> = quality.role_classes[0]
            .criteria
            .iter()
            .map(|c| (c.criterion.as_str(), c.class))
            .collect();
        prop_assert_eq!(classes["specificity"], 2);
        prop_assert_eq!(classes["exposure"], 1);
        prop_assert_eq!(classes["suitability"], 2);
        prop_assert!(quality.limitations.iter()
            .any(|l| l.starts_with("specificity_previous_unknown")));
        prop_assert!(quality.limitations.iter()
            .any(|l| l.starts_with("exposure_missing")));
    }
}

fn document_single_slot() -> ResolverInput {
    let mut input = ResolverInput {
        schema_version: SUPPORTED_SCHEMA_VERSION,
        session: Session {
            date: "2027-01-04".to_string(),
            session_type: "squat".to_string(),
            hinge_day_by_type: BTreeMap::from([
                ("squat".to_string(), false),
                ("hinge".to_string(), true),
                ("bench_squat".to_string(), false),
                ("bench_hinge".to_string(), true),
            ]),
            hinge_day: false,
        },
        slots: vec![SlotInput {
            group_shape: Vec::new(),
            id: "main".to_string(),
            role: Role::Main,
            essential: true,
            scheme: Scheme {
                sets: 3,
                reps_low: 5,
                reps_high: 8,
                rir_low: Some(rir(2)),
                rir_high: Some(rir(3)),
                rest_seconds: Some(90),
                load_source: LoadSource::E1rm,
                power: false,
                quality_stop: None,
            },
            permitted_patterns: vec!["squat".to_string()],
            allow_top_set: true,
            flare_override: None,
            dup: None,
            previous_choice: None,
            candidates: vec![candidate(
                "only".to_string(),
                "squat",
                (false, false, false, true, true, false),
                1,
                Some(0.0),
                true,
            )],
        }],
        choose_one_groups: Vec::new(),
        constraints: Constraints {
            required_patterns: vec!["squat".to_string()],
            spinal: SpinalConstraint {
                cap: 6.0,
                spent: 0.0,
                set_factors: vec![resolver_core::input::BandFactor {
                    max: 1000.0,
                    factor: 1.0,
                }],
                intensity_factors: vec![resolver_core::input::BandFactor {
                    max: 10.0,
                    factor: 1.0,
                }],
            },
            volume: VolumeConstraint {
                groups: vec![VolumeGroupConstraint {
                    group: "squat".to_string(),
                    target_sets: 6.0,
                    done_sets: 3.0,
                }],
                band_low_total_sets: 5.0,
                band_high_total_sets: 7.0,
                tolerance: 0.10,
                band_min_sets: 1.0,
            },
            time_target_minutes: Some(90),
            top_set: TopSetConstraint {
                intent: TopSetIntent::Off,
                backoff_percent: 0.85,
                fallback_above_rir: rir(2),
                max_absorbed_rir_bump: 1,
                rir_by_scheme: BTreeMap::from([
                    ("maximal".to_string(), rir(1)),
                    ("strength".to_string(), rir(2)),
                ]),
                default_rir: rir(2),
                top_rir: Some(rir(1)),
                blockers: TopSetBlockers { taper: false },
            },
        },
        modifiers: modifier_inputs(),
        calendar: calendar_input(),
        undulation: undulation_disabled(),
        under_mev: under_mev_disabled(),
        deload: deload_neutral(),
        back_flare: None,
        trims: trim_facts(6.0, &["squat"]),
        session_fit: session_fit_facts(),
        settings: Settings {
            dwell: DwellSettings {
                target: 7,
                tau: 0.5,
                probability: 0.10,
                exploration_floor: 0.10,
                seed: Some(1),
            },
            node_budget: 200_000,
            role_quality: role_quality_settings(),
            eligibility: EligibilitySettings {
                require_can_do: false,
                unrated_mode: UnratedMode::Confirm,
                will_do_blocks: true,
                feels_bad_blocks: true,
            },
            injury_preference: InjuryPreferenceSettings {
                enabled: false,
                active_regions: Vec::new(),
                level_values: BTreeMap::new(),
                region_weights: BTreeMap::new(),
            },
            warmup: WarmupSettings {
                enabled: true,
                percents: vec![0.5],
                reps: vec![5],
                bar_kg: 20.0,
                bar_reps: 10,
                apply_to_essential: true,
            },
            time: TimeSettings {
                set_seconds: 30.0,
                warmup_estimate_minutes: 5.0,
                warmup_set_seconds: 30.0,
            },
            modifiers: modifier_settings(),
            competition: competition_settings(),
            load_adjustment: load_adjustment_settings(),
        },
        accessory_shape: None,
        resolved_accessory_shape: None,
        resolved_undulation: None,
        derived_vbt: None,
        catalogue: None,
        safety: safety_for(&[]),
        history: history_for(&[]),
        volume: volume_for(&[], 0.0),
    };
    input.safety = safety_for(&input.slots);
    input.history = history_for(&input.slots);
    input.volume = volume_for(&input.slots, 0.0);
    // Single-slot oracle: squat-only ledger, target 6, band
    // 5.4..6.6 at tolerance 0.10; done/spent derive from the
    // continuity rows (3 done squat sets, no spinal prior).
    input
        .volume
        .policy
        .volume
        .landmarks
        .retain(|row| row.group == "squat");
    input.volume.policy.budget.weekly_target = vec![GroupSets {
        group: "squat".to_string(),
        sets: 6.0,
    }];
    input.volume.policy.budget.weekly_target_effective =
        input.volume.policy.budget.weekly_target.clone();
    input
}

//! Builders for unit tests: one synthetic candidate/slot/input that each
//! test mutates in exactly the dimension it exercises. Synthetic data
//! only; no real history.

use std::collections::BTreeMap;

use crate::input::{
    AttributionConfidence, BackFlarePolicy, BandFactor, BudgetPolicy, Candidate,
    CandidateLoadAdjustment, ClassScale, Constraints, ContinuityBandEstimate, ContinuityBandStatus,
    ContinuityBands, ContinuityCalibration, ContinuityPolicy, DecayPolicy, DeloadConfigFacts,
    DeloadInput, DeloadPolicy, DeloadPresentation, DeloadSchedule, DemandLevel, DoseCeiling,
    DwellSettings, E1rmPolicy, E1rmSelector, EligibilitySettings, ExerciseLink, ExerciseProjection,
    ExposurePolicy, ExposureSettings, ExposureTrimFacts, FactorBand, FlarePolicy, GroupSets,
    HistoryInput, HistorySet, InjuryPreferenceSettings, InjuryRegionPolicy, LandmarkPolicy,
    LedgerCoverage, LiftPolicy, LoadAdjustmentSettings, LoadCeilingPolicy, LoadFact, LoadFactKind,
    LoadSource, LoadUnknownReason, LoadWeights, LocalDeloadPolicy, LocalDeloadScope, MinimumFacts,
    ModifierInputs, ModifierSettings, MrvGroupFact, MrvTrimFacts, PatternPolicy, ProgressionPolicy,
    ReactiveDeloadPolicy, RirWindow, Role, RoleQualityCriteria, RoleQualitySettings, SafetyInput,
    ScheduledDeloadPolicy, Scheme, SelectionTax, Session, SessionFitConfig, SessionFitFacts,
    SetAccounting, Settings, SlotInput, SpinalConstraint, SpinalPolicy, SpinalTrimFacts,
    Suitability, SuitabilityClasses, SuitabilityRow, SymptomRow, TaxMandatoryAxes, TechniqueFacts,
    TimeFitFacts, TimeSettings, TopSetBlockers, TopSetConstraint, TopSetIntent, TrimFacts,
    UnderMevInput, UnratedMode, VbtPolicy, VolumeConstraint, VolumeGroupConstraint, VolumeInput,
    VolumeLedgerPolicy, VolumePolicy, WarmupSettings, SUPPORTED_SCHEMA_VERSION,
};
use crate::rir::WorkingRir;
use crate::ResolverInput;

/// A working RIR literal for tests: panics on a value outside
/// the effort scale, so a test cannot state the warm-up
/// sentinel as a target either.
#[must_use]
pub fn rir(value: u32) -> WorkingRir {
    WorkingRir::new(value).expect("test RIR literal must be a working RIR (0..=5)")
}

/// Calibration fact with no observed returns: every band
/// insufficient, fixed multipliers stand. Gate values restate
/// `continuity-calibration.v1.yaml` as the exporter supplies them;
/// tests that judge calibration mutate the band they exercise.
#[must_use]
pub fn continuity_calibration() -> ContinuityCalibration {
    fn band() -> ContinuityBandEstimate {
        ContinuityBandEstimate {
            status: ContinuityBandStatus::Insufficient,
            factor: None,
            n: 0,
            median: None,
            ci_low: None,
            ci_high: None,
            reason: "0 return(s) in this band, 0 total; need 5/12; fixed rule kept".to_string(),
        }
    }
    ContinuityCalibration {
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
    }
}

/// Role-quality settings with the values of `resolver-role-quality.v1.yaml`
/// (the exporter supplies these in production; tests supply them here).
#[allow(clippy::too_many_lines)]
pub fn role_quality_settings() -> RoleQualitySettings {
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

pub fn candidate(exercise_id: &str, pattern: &str) -> Candidate {
    Candidate {
        exercise_id: exercise_id.to_string(),
        pattern: Some(pattern.to_string()),
        volume_target_key: Some(pattern.to_string()),
        primary_muscles: vec![format!("{pattern}_muscle")],
        main_lift: false,
        primary_compound: false,
        loadable: true,
        time_based: false,
        spinal_cost: Some(0.0),
        selection_tax: Some(SelectionTax {
            axial: 1,
            systemic: 1,
            skill: 1,
            rom: 1,
        }),
        demands: BTreeMap::from([("local_muscular".to_string(), DemandLevel::Moderate)]),
        dwell_count: 1,
        taxonomy_flags: Vec::new(),
        last_choice_date: None,
        suitability: Some(Suitability {
            can_do: true,
            will_do: true,
            feels_bad: false,
        }),
        vetoed: false,
        veto_reason: None,
        injury_excluded: false,
        pattern_disabled: false,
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
        // Default synthetic shape: e1RM scheme, no basis, no
        // earlier load — an explicit unknown fact.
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

/// Load-adjustment settings with the values of `thresholds.v1.yaml`
/// `load_adjustment` (the exporter supplies these in production).
#[must_use]
pub fn load_adjustment_settings() -> LoadAdjustmentSettings {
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

/// Neutral trim facts: exposure opt-in off, MRV cap on for the
/// squat landmark, spinal week 2027-W01 under a cap nothing
/// reaches (band factors as in the PRG-SPINE-001 params; the
/// same factors the constraint supplies, as one policy).
#[must_use]
pub fn trim_facts() -> TrimFacts {
    TrimFacts {
        exposure: ExposureTrimFacts {
            enabled: false,
            signal: crate::input::ExposureSignal::Unknown,
            ratio: None,
            abstain: Vec::new(),
            groups: Vec::new(),
            max_sets_per_session: 2,
            max_sets_per_item: 1,
            floor_sets: 1,
        },
        mrv: MrvTrimFacts {
            enabled: true,
            groups: vec![MrvGroupFact {
                group: "squat".to_string(),
                mrv: 14,
                prior_sets: 0,
            }],
        },
        spinal: SpinalTrimFacts {
            week: "2027-W01".to_string(),
            cap: 6.0,
            prior_cost: 0.0,
            prior_mix: Vec::new(),
            set_factors: vec![
                BandFactor {
                    max: 3.0,
                    factor: 0.85,
                },
                BandFactor {
                    max: 5.0,
                    factor: 1.0,
                },
                BandFactor {
                    max: 1000.0,
                    factor: 1.15,
                },
            ],
            intensity_factors: vec![
                BandFactor {
                    max: 0.75,
                    factor: 0.85,
                },
                BandFactor {
                    max: 0.85,
                    factor: 1.0,
                },
                BandFactor {
                    max: 10.0,
                    factor: 1.15,
                },
            ],
        },
    }
}

/// Neutral deload facts (schema v23): shipped `deload.v1.yaml`
/// policy values, presentation `none`, no schedule rows, so the
/// derivation states not-evaluated and changes nothing. Tests
/// that judge a trigger set the presentation and rows they
/// exercise.
#[must_use]
pub fn deload_input() -> DeloadInput {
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

/// Neutral session-fit facts with the values of the YAML documents
/// (technique/minimum unrequested, time target generous).
#[must_use]
pub fn session_fit_facts() -> SessionFitFacts {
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
        time_fit: TimeFitFacts {
            enabled: true,
            target_minutes: 90,
        },
        accessory_fallback_enabled: true,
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

pub fn slot(id: &str, role: Role, essential: bool, candidates: Vec<Candidate>) -> SlotInput {
    let permitted_patterns = {
        let mut patterns: Vec<String> = Vec::new();
        for candidate in &candidates {
            if let Some(pattern) = &candidate.pattern {
                if !patterns.contains(pattern) {
                    patterns.push(pattern.clone());
                }
            }
        }
        patterns
    };
    SlotInput {
        group_shape: Vec::new(),
        id: id.to_string(),
        role,
        essential,
        scheme: Scheme {
            sets: 3,
            reps_low: 5,
            reps_high: 8,
            rir_low: Some(rir(2)),
            rir_high: Some(rir(3)),
            rest_seconds: Some(120),
            load_source: LoadSource::E1rm,
            power: role == Role::Power,
            quality_stop: (role == Role::Power)
                .then(|| "Maximal intent; stop when quality drops".to_string()),
        },
        permitted_patterns,
        allow_top_set: true,
        flare_override: None,
        dup: None,
        previous_choice: None,
        candidates,
    }
}

/// One main slot (`main`, pattern `squat`, candidates `a`/`b`), spinal
/// cap 6 spent 0, one volume group, dwell seed pinned. Tests mutate.
#[allow(clippy::too_many_lines)]
pub fn input() -> ResolverInput {
    ResolverInput {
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
        calendar: crate::input::CalendarInput {
            block_start_date: None,
            last_session_date: None,
            session_dates: Vec::new(),
            measured_override_dates: Vec::new(),
            break_intervals: Vec::new(),
            competition_date: None,
            long_gap_days: 56,
        },
        slots: vec![slot(
            "main",
            Role::Main,
            true,
            vec![candidate("a", "squat"), candidate("b", "squat")],
        )],
        choose_one_groups: Vec::new(),
        constraints: Constraints {
            required_patterns: vec!["squat".to_string()],
            spinal: SpinalConstraint {
                cap: 6.0,
                spent: 0.0,
                set_factors: trim_facts().spinal.set_factors,
                intensity_factors: trim_facts().spinal.intensity_factors,
            },
            volume: VolumeConstraint {
                groups: vec![VolumeGroupConstraint {
                    group: "squat".to_string(),
                    target_sets: 6.0,
                    done_sets: 3.0,
                }],
                band_low_total_sets: 5.4,
                band_high_total_sets: 6.6,
                tolerance: 0.10,
                band_min_sets: 1.0,
            },
            time_target_minutes: Some(90),
            top_set: TopSetConstraint {
                intent: TopSetIntent::Off,
                backoff_percent: 0.85,
                fallback_above_rir: rir(2),
                // The YAML policy value (DEC-RESOLVER-14), as the
                // exporter supplies it; tests that judge the limit
                // restate it explicitly.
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
        modifiers: ModifierInputs {
            flare: Some(crate::input::FlareReading {
                level: 0,
                severity: crate::input::FlareSeverity::None,
            }),
            continuity_calibration: continuity_calibration(),
        },
        undulation: crate::input::UndulationInput {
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
        },
        under_mev: UnderMevInput {
            enabled: false,
            add_sets: 1,
            allow_main_top_up: false,
            groups: Vec::new(),
        },
        deload: deload_input(),
        back_flare: None,
        trims: trim_facts(),
        session_fit: session_fit_facts(),
        settings: Settings {
            dwell: DwellSettings {
                target: 7,
                tau: 0.5,
                probability: 0.10,
                exploration_floor: 0.10,
                seed: Some(42),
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
            modifiers: ModifierSettings {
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
                automatic_load_stack_floor: 0.80,
            },
            competition: crate::input::CompetitionSettings {
                override_enabled: true,
                peak_weeks: 4,
                taper_days: 7,
            },
            load_adjustment: load_adjustment_settings(),
        },
        accessory_shape: None,
        resolved_accessory_shape: None,
        resolved_undulation: None,
        derived_vbt: None,
        catalogue: None,
        safety: safety(),
        history: history(),
        volume: volume(),
    }
}

/// Neutral volume-history block (schema v22): a one-group squat
/// ledger (target 6, landmark MEV 6 / MAV 8-12 / MRV 14), no
/// breaks/exemptions/deloads, and a projection for both default
/// candidates. Three continuity sets today (in `history`) make
/// the derived done count 3 against the target 6. Tests that
/// judge a volume derivation mutate the rows/policy they
/// exercise.
#[must_use]
pub fn volume() -> VolumeInput {
    let projection = |pattern: &str| ExerciseProjection {
        label: pattern.to_string(),
        pattern: Some(pattern.to_string()),
        volume_target_key: Some(pattern.to_string()),
        primary_muscles: vec![format!("{pattern}_muscle")],
        taxonomy_flags: Vec::new(),
        high_fatigue_spinal: false,
        spinal_cost: None,
    };
    VolumeInput {
        breaks: Vec::new(),
        deload_applied_dates: Vec::new(),
        exemptions: Vec::new(),
        exercise_projection: BTreeMap::from([
            ("a".to_string(), projection("squat")),
            ("b".to_string(), projection("squat")),
        ]),
        policy: VolumePolicy {
            volume: VolumeLedgerPolicy {
                window_weeks: 4,
                ledger_coverage: LedgerCoverage::Unknown,
                set_accounting: SetAccounting::Hard,
                indirect_by_group: Vec::new(),
                landmarks: vec![LandmarkPolicy {
                    group: "squat".to_string(),
                    mev: 6.0,
                    mav_low: 8.0,
                    mav_high: 12.0,
                    mrv: 14.0,
                }],
                under_mev_weeks: 3,
                pattern_volume_keys: BTreeMap::from([("squat".to_string(), "squat".to_string())]),
            },
            budget: BudgetPolicy {
                weekly_target: vec![GroupSets {
                    group: "squat".to_string(),
                    sets: 6.0,
                }],
                weekly_target_effective: vec![GroupSets {
                    group: "squat".to_string(),
                    sets: 6.0,
                }],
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

/// Neutral safety document: a settled back reading, both
/// default candidates rated able/willing, the squat pattern
/// enabled, no constraints and no active injury region.
/// Tests that judge safety mutate the rows/policy they
/// exercise (schema v19, issue #98 PR 2).
#[must_use]
#[allow(clippy::too_many_lines)] // one literal policy block
/// Neutral training-history block: one prior working day for
/// each candidate (dwell 1, last choice the day before the
/// session) and no set rows, under the YAML policy values. A
/// test that exercises a history derivation replaces the rows
/// or policy it judges.
pub fn history() -> HistoryInput {
    let mut candidate_days = BTreeMap::new();
    candidate_days.insert("a".to_string(), vec!["2027-01-03".to_string()]);
    candidate_days.insert("b".to_string(), vec!["2027-01-03".to_string()]);
    let mut dwell_counts = BTreeMap::new();
    dwell_counts.insert("a".to_string(), 1);
    dwell_counts.insert("b".to_string(), 1);
    let mut equivalents = BTreeMap::new();
    equivalents.insert("a".to_string(), Vec::new());
    equivalents.insert("b".to_string(), Vec::new());
    let mut e1rm_applicable = BTreeMap::new();
    e1rm_applicable.insert("a".to_string(), true);
    e1rm_applicable.insert("b".to_string(), true);
    let mut family_by_exercise = BTreeMap::new();
    family_by_exercise.insert("a".to_string(), None);
    family_by_exercise.insert("b".to_string(), None);
    let mut target_rir_by_exercise = BTreeMap::new();
    for exercise_id in ["a", "b"] {
        target_rir_by_exercise.insert(
            exercise_id.to_string(),
            RirWindow {
                min: rir(2),
                max: rir(3),
            },
        );
    }
    let mut rep_range_top_by_exercise = BTreeMap::new();
    rep_range_top_by_exercise.insert("a".to_string(), None);
    rep_range_top_by_exercise.insert("b".to_string(), None);
    HistoryInput {
        candidate_days,
        dwell_counts,
        equivalents,
        e1rm_applicable,
        e1rm_sets: Vec::new(),
        load_sets: Vec::new(),
        lift_sets: Vec::new(),
        vbt_sets: Vec::new(),
        // Three squat sets on the session date: the derived
        // weekly done count (3 of target 6) the volume ledger
        // tests read.
        continuity_sets: (1..=3)
            .map(|id| history_set(id, "a", "2027-01-04", Some(100.0), Some(5.0), Some(2.0)))
            .collect(),
        overrides: Vec::new(),
        withdrawals: Vec::new(),
        e1rm_policy: E1rmPolicy {
            plausibility: crate::input::PlausibilityPolicy {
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

/// One synthetic history set row.
#[allow(clippy::too_many_arguments)]
pub fn history_set(
    set_id: u64,
    exercise_id: &str,
    date: &str,
    load_kg: Option<f64>,
    reps: Option<f64>,
    rir_value: Option<f64>,
) -> HistorySet {
    HistorySet {
        set_id,
        session_id: format!("s-{date}"),
        exercise_id: exercise_id.to_string(),
        date: date.to_string(),
        load_kg,
        load_basis: Some("total".to_string()),
        reps,
        rir: rir_value,
        is_working_set: true,
        flags: Vec::new(),
        velocity_mps: None,
    }
}

pub fn safety() -> SafetyInput {
    fn link() -> ExerciseLink {
        ExerciseLink {
            patterns: Vec::new(),
            muscles: Vec::new(),
            flags: Vec::new(),
            exercises: Vec::new(),
        }
    }
    SafetyInput {
        athlete_state_recorded: false,
        symptom_rows: vec![SymptomRow {
            log_id: 1,
            region: "low_back".to_string(),
            logged_on: "2027-01-03".to_string(),
            recorded_on: "2027-01-03".to_string(),
            timing: "morning".to_string(),
            level: 0,
            attributed_session_id: None,
            attributed_exercise_id: None,
            attribution_confidence: None,
        }],
        suitability_rows: ["a", "b"]
            .iter()
            .map(|exercise_id| SuitabilityRow {
                exercise_id: (*exercise_id).to_string(),
                rated_on: "2027-01-01".to_string(),
                can_do: Some(true),
                will_do: Some(true),
                feels_bad: Some(false),
            })
            .collect(),
        constraint_rows: Vec::new(),
        injury_regions: vec![InjuryRegionPolicy {
            region: "low_back".to_string(),
            label: "Low back".to_string(),
            signal_enabled: true,
            deload_enabled: true,
            attribution_scope_enabled: false,
            min_session_load: 2,
            max_entry_age_days: 14,
            direct: link(),
            indirect: link(),
            irritants: link(),
        }],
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
        patterns: BTreeMap::from([(
            "squat".to_string(),
            PatternPolicy {
                enabled: true,
                power: false,
            },
        )]),
    }
}

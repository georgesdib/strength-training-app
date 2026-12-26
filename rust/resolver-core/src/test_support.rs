//! Builders for unit tests: one synthetic candidate/slot/input that each
//! test mutates in exactly the dimension it exercises. Synthetic data
//! only; no real history.

use std::collections::BTreeMap;

use crate::input::{
    Candidate, Constraints, DemandLevel, DwellSettings, EligibilitySettings,
    InjuryPreferenceSettings, LoadSource, ModifierInputs, ModifierSettings, Role,
    RoleQualityCriteria, Scheme, SelectionTax, Session, Settings, SlotInput, SpinalConstraint,
    Suitability, TimeSettings, TopSetBlockers, TopSetConstraint, TopSetIntent, UnratedMode,
    VolumeConstraint, VolumeGroupConstraint, WarmupSettings, SUPPORTED_SCHEMA_VERSION,
};
use crate::ResolverInput;

pub fn candidate(exercise_id: &str, pattern: &str) -> Candidate {
    Candidate {
        exercise_id: exercise_id.to_string(),
        pattern: Some(pattern.to_string()),
        family: Some(pattern.to_string()),
        lift_group_family: Some(pattern.to_string()),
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
        injury_regions: Vec::new(),
        continuity: None,
        top_set_safety_override: false,
        equipment: None,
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
        id: id.to_string(),
        role,
        essential,
        scheme: Scheme {
            sets: 3,
            reps_low: 5,
            reps_high: 8,
            rir_low: Some(2),
            rir_high: Some(3),
            rest_seconds: Some(120),
            load_source: LoadSource::E1rm,
            power: role == Role::Power,
            quality_stop: None,
        },
        permitted_patterns,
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
                fallback_above_rir: 2,
                top_rir: 1,
                blockers: TopSetBlockers {
                    deload: false,
                    taper: false,
                    adjustment: false,
                    readiness_drop_steps: 0,
                    flare: false,
                },
            },
        },
        modifiers: ModifierInputs {
            readiness_step: Some(0),
            deload: Some(false),
            taper: Some(false),
            flare_level: Some(0),
            adjustment: Some(false),
        },
        settings: Settings {
            dwell: DwellSettings {
                target: 7,
                tau: 0.5,
                probability: 0.10,
                seed: Some(42),
            },
            node_budget: 200_000,
            role_quality_criteria: RoleQualityCriteria {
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
                readiness_step_fraction: 0.025,
                readiness_max_steps: 2,
                deload_load_multiplier: 0.90,
                deload_rir_add: 1,
                taper_load_multiplier: 0.95,
                flare_load_multiplier: 0.90,
                flare_rir_floor: 3,
                mild_flare_rir_floor: 2,
                continuity_medium_gap_days: 28,
                continuity_long_gap_days: 56,
                continuity_medium_multiplier: 0.95,
                continuity_long_multiplier: 0.90,
                continuity_rir_bump: 1,
                continuity_anchor_max_excess: 0.0,
                min_factor: 0.75,
                max_factor: 1.05,
            },
        },
    }
}

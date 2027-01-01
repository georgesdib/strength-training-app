//! Narrow read-only spinal and continuity contracts (issue #145).
//!
//! Both run the same functions `prepare` runs ([`weekly_spinal`] and
//! [`fit_continuity`]) over only the rows and policy those read.
//! No session document, candidate pools or selection search.

use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};

use crate::dates::Date;
use crate::history::{self, ContinuitySet};
use crate::input::{BandFactor, ContinuityBand, ContinuityPolicy, ModifierSettings, SpinalPolicy};
use crate::output::ContinuityBandOutcomes;
use crate::volume_history::{self, HistoryCutoff, SpinalClass, SpinalRules, SpinalSet};
use crate::ResolveError;

fn invalid(message: impl Into<String>) -> ResolveError {
    ResolveError::InvalidInput {
        message: message.into(),
    }
}

/// One clean working set with the raw fields e1RM needs.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyHistorySet {
    pub set_id: u64,
    pub session_id: String,
    pub exercise_id: String,
    pub date: String,
    pub load_kg: Option<f64>,
    pub reps: Option<f64>,
    pub rir: Option<f64>,
    pub is_working_set: bool,
}

/// Validate identity, dates and finiteness; returns the parsed dates.
fn validate_sets(sets: &[ReadOnlyHistorySet]) -> Result<Vec<Date>, ResolveError> {
    let mut seen = BTreeSet::new();
    sets.iter()
        .map(|set| {
            if !seen.insert(set.set_id) {
                return Err(invalid(format!("sets repeats set_id {}", set.set_id)));
            }
            if !set.is_working_set {
                return Err(invalid(format!("set {} is not a working set", set.set_id)));
            }
            if [set.load_kg, set.reps, set.rir]
                .iter()
                .any(|value| value.is_some_and(|value| !value.is_finite()))
            {
                return Err(invalid(format!("set {} is not finite", set.set_id)));
            }
            parse_date(&set.date)
        })
        .collect()
}

fn parse_date(value: &str) -> Result<Date, ResolveError> {
    (value.len() == 10)
        .then(|| Date::parse_prefix(value))
        .flatten()
        .ok_or_else(|| invalid(format!("date {value:?} is not an ISO date")))
}

/// Weekly spinal cost input. The week is the ISO week of `date`,
/// with `date` itself included.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlySpinalDocument {
    pub schema_version: u32,
    pub date: String,
    pub sets: Vec<ReadOnlyHistorySet>,
    pub exercises: BTreeMap<String, ReadOnlySpinalExercise>,
    pub max_usable_reps: u32,
    pub policy: SpinalPolicy,
    pub cap: f64,
    pub set_factors: Vec<BandFactor>,
    pub intensity_factors: Vec<BandFactor>,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlySpinalExercise {
    pub pattern: Option<String>,
    pub high_fatigue_spinal: bool,
    pub spinal_cost: Option<f64>,
    pub e1rm_applicable: bool,
}

/// One (session, exercise) exposure's share of the week.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct SpinalContribution {
    pub session_id: String,
    pub exercise_id: String,
    pub sets: u32,
    /// Mean load/e1RM; `None` when unknown (neutral factor).
    pub intensity: Option<f64>,
    pub base_cost: f64,
    pub set_factor: f64,
    pub intensity_factor: f64,
    pub cost: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlySpinalOutput {
    pub schema_version: u32,
    pub week: String,
    pub cost: f64,
    pub cap: f64,
    pub contributions: Vec<SpinalContribution>,
    /// High-fatigue exercises uncounted for lack of a base cost.
    pub unknown_cost_exercises: Vec<String>,
}

/// # Errors
/// [`ResolveError::InvalidInput`] for malformed rows or policy.
pub fn derive_spinal(
    document: &ReadOnlySpinalDocument,
) -> Result<ReadOnlySpinalOutput, ResolveError> {
    let day = parse_date(&document.date)?;
    let dates = validate_sets(&document.sets)?;
    volume_history::validate_spinal_policy(&document.policy)?;
    if !document.cap.is_finite() || document.cap < 0.0 {
        return Err(invalid("cap must be finite and non-negative"));
    }
    crate::resolve::validate_spinal_bands(&document.set_factors, &document.intensity_factors)?;
    if let Some((id, _)) = document.exercises.iter().find(|(_, exercise)| {
        exercise
            .spinal_cost
            .is_some_and(|cost| !cost.is_finite() || cost < 0.0)
    }) {
        return Err(invalid(format!(
            "exercises.{id}.spinal_cost is out of range"
        )));
    }
    let week = volume_history::weekly_spinal(
        document
            .sets
            .iter()
            .zip(&dates)
            .map(|(set, date)| SpinalSet {
                session_id: &set.session_id,
                exercise_id: &set.exercise_id,
                date: *date,
                load_kg: set.load_kg,
                reps: set.reps,
                rir: set.rir,
            }),
        |exercise_id| {
            document
                .exercises
                .get(exercise_id)
                .map(|exercise| SpinalClass {
                    pattern: exercise.pattern.as_deref(),
                    high_fatigue_spinal: exercise.high_fatigue_spinal,
                    spinal_cost: exercise.spinal_cost,
                    e1rm_applicable: exercise.e1rm_applicable,
                })
        },
        &SpinalRules {
            policy: &document.policy,
            set_factors: &document.set_factors,
            intensity_factors: &document.intensity_factors,
            max_usable_reps: document.max_usable_reps,
        },
        HistoryCutoff::ThroughDate(day),
    );
    Ok(ReadOnlySpinalOutput {
        schema_version: document.schema_version,
        week: day.iso_week_label(),
        cost: week.cost,
        cap: document.cap,
        contributions: week.contributions,
        unknown_cost_exercises: week.unknown_cost.into_iter().collect(),
    })
}

/// Gap cut-points and the fixed load multipliers continuity keeps
/// when a band is not calibrated.
#[derive(Debug, Clone, Copy, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ContinuityTiers {
    pub short_gap_days: u32,
    pub medium_gap_days: u32,
    pub long_gap_days: u32,
    pub medium_multiplier: f64,
    pub long_multiplier: f64,
}

impl From<&ModifierSettings> for ContinuityTiers {
    fn from(settings: &ModifierSettings) -> Self {
        Self {
            short_gap_days: settings.continuity_short_gap_days,
            medium_gap_days: settings.continuity_medium_gap_days,
            long_gap_days: settings.continuity_long_gap_days,
            medium_multiplier: settings.continuity_medium_multiplier,
            long_multiplier: settings.continuity_long_multiplier,
        }
    }
}

impl ContinuityTiers {
    pub(crate) fn fixed_factor(&self, band: ContinuityBand) -> f64 {
        match band {
            ContinuityBand::Short => 1.0,
            ContinuityBand::Medium => self.medium_multiplier,
            ContinuityBand::Long => self.long_multiplier,
        }
    }
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyContinuityDocument {
    pub schema_version: u32,
    pub date: String,
    /// Every clean working set at or before `date`.
    pub sets: Vec<ReadOnlyHistorySet>,
    /// Absent exercises are not applicable (fail closed).
    pub e1rm_applicable: BTreeMap<String, bool>,
    pub max_usable_reps: u32,
    pub tiers: ContinuityTiers,
    pub policy: ContinuityPolicy,
}

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyContinuityOutput {
    pub schema_version: u32,
    pub n_total: u32,
    pub applied: bool,
    pub bands: ContinuityBandOutcomes,
}

/// # Errors
/// [`ResolveError::InvalidInput`] for malformed rows or policy.
pub fn derive_continuity(
    document: &ReadOnlyContinuityDocument,
) -> Result<ReadOnlyContinuityOutput, ResolveError> {
    let day = parse_date(&document.date)?;
    validate_sets(&document.sets)?;
    history::validate_continuity_policy(&document.policy)?;
    let tiers = document.tiers;
    crate::resolve::validate_continuity_tiers(
        tiers.short_gap_days,
        tiers.medium_gap_days,
        tiers.long_gap_days,
        tiers.medium_multiplier,
        tiers.long_multiplier,
    )?;
    let calibration = history::fit_continuity(
        document.sets.iter().map(|set| ContinuitySet {
            exercise_id: &set.exercise_id,
            date: &set.date,
            load_kg: set.load_kg,
            reps: set.reps,
            rir: set.rir,
            is_working_set: set.is_working_set,
        }),
        |exercise_id| {
            document
                .e1rm_applicable
                .get(exercise_id)
                .copied()
                .unwrap_or(false)
        },
        document.max_usable_reps,
        &tiers,
        &document.policy,
        HistoryCutoff::ThroughDate(day),
    );
    let bands =
        crate::programme::continuity_band_outcomes(&calibration, |band| tiers.fixed_factor(band));
    Ok(ReadOnlyContinuityOutput {
        schema_version: document.schema_version,
        n_total: calibration.n_total,
        applied: bands.short.applied || bands.medium.applied || bands.long.applied,
        bands,
    })
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{ContinuityBandStatus, ExerciseProjection, HistorySet, ResolverInput};
    use crate::test_support::input;

    fn set(set_id: u64, session: &str, date: &str, load: Option<f64>) -> ReadOnlyHistorySet {
        ReadOnlyHistorySet {
            set_id,
            session_id: session.to_string(),
            exercise_id: "squat_a".to_string(),
            date: date.to_string(),
            load_kg: load,
            reps: Some(5.0),
            rir: Some(2.0),
            is_working_set: true,
        }
    }

    /// Canonical session document with one spinal lift, and its rows.
    fn canonical(date: &str, sets: &[ReadOnlyHistorySet]) -> ResolverInput {
        let mut out = input();
        out.session.date = date.to_string();
        out.volume.exercise_projection.insert(
            "squat_a".to_string(),
            ExerciseProjection {
                label: "test".to_string(),
                pattern: Some("squat".to_string()),
                volume_target_key: Some("squat".to_string()),
                primary_muscles: Vec::new(),
                taxonomy_flags: Vec::new(),
                high_fatigue_spinal: true,
                spinal_cost: Some(2.0),
            },
        );
        out.history
            .e1rm_applicable
            .insert("squat_a".to_string(), true);
        out.history.continuity_sets = sets
            .iter()
            .map(|row| HistorySet {
                set_id: row.set_id,
                session_id: row.session_id.clone(),
                exercise_id: row.exercise_id.clone(),
                date: row.date.clone(),
                load_kg: row.load_kg,
                load_basis: None,
                reps: row.reps,
                rir: row.rir,
                is_working_set: true,
                flags: Vec::new(),
                velocity_mps: None,
            })
            .collect();
        out
    }

    fn spinal_document(date: &str, sets: Vec<ReadOnlyHistorySet>) -> ReadOnlySpinalDocument {
        let out = canonical(date, &sets);
        ReadOnlySpinalDocument {
            schema_version: out.schema_version,
            date: date.to_string(),
            sets,
            exercises: BTreeMap::from([(
                "squat_a".to_string(),
                ReadOnlySpinalExercise {
                    pattern: Some("squat".to_string()),
                    high_fatigue_spinal: true,
                    spinal_cost: Some(2.0),
                    e1rm_applicable: true,
                },
            )]),
            max_usable_reps: out.history.e1rm_policy.max_usable_reps,
            policy: out.volume.policy.spinal.clone(),
            cap: out.constraints.spinal.cap,
            set_factors: out.constraints.spinal.set_factors.clone(),
            intensity_factors: out.constraints.spinal.intensity_factors.clone(),
        }
    }

    #[test]
    fn spinal_cutoffs_differ_only_on_the_as_of_date() {
        // 2027-01-04 is a Monday; 01-03 belongs to the previous week.
        let sets = vec![
            set(1, "old", "2027-01-03", Some(100.0)),
            set(2, "mon", "2027-01-04", Some(100.0)),
            set(3, "wed", "2027-01-06", Some(100.0)),
            set(4, "thu", "2027-01-07", Some(100.0)),
        ];
        let canonical = crate::prepare::prepare(&canonical("2027-01-06", &sets)).unwrap();
        let narrow = derive_spinal(&spinal_document("2027-01-06", sets.clone())).unwrap();
        let sessions: Vec<_> = narrow
            .contributions
            .iter()
            .map(|row| row.session_id.as_str())
            .collect();
        assert_eq!(sessions, ["mon", "wed"]);
        // Read-only as of Tuesday equals prescription for Wednesday.
        let through_tuesday = derive_spinal(&spinal_document("2027-01-05", sets)).unwrap();
        assert_eq!(through_tuesday.cost, canonical.constraints.spinal.spent);
        assert!(narrow.cost > canonical.constraints.spinal.spent);
    }

    #[test]
    fn spinal_sunday_closes_the_week_and_empty_week_is_zero() {
        let sets = vec![set(1, "sun", "2027-01-10", Some(100.0))];
        let sunday = derive_spinal(&spinal_document("2027-01-10", sets.clone())).unwrap();
        assert_eq!(sunday.contributions.len(), 1);
        let monday = derive_spinal(&spinal_document("2027-01-11", sets)).unwrap();
        assert_eq!((monday.cost, monday.contributions.len()), (0.0, 0));
    }

    #[test]
    fn spinal_intensity_cost_precedence_and_exclusions() {
        // A missing load poisons the mean; a zero load does not.
        let sets = vec![
            set(1, "a", "2027-01-04", Some(100.0)),
            set(2, "a", "2027-01-04", None),
            set(3, "b", "2027-01-04", Some(100.0)),
            set(4, "b", "2027-01-04", Some(0.0)),
        ];
        let mut document = spinal_document("2027-01-04", sets);
        let taxonomy = derive_spinal(&document).unwrap();
        assert_eq!(taxonomy.contributions[0].intensity, None);
        assert_eq!(taxonomy.contributions[0].intensity_factor, 1.0);
        assert!(taxonomy.contributions[1].intensity.is_some());
        assert_eq!(taxonomy.contributions[1].sets, 2);
        assert_eq!(taxonomy.contributions[0].base_cost, 2.0);

        document.policy.costs.insert("squat_a".to_string(), 7.0);
        assert_eq!(
            derive_spinal(&document).unwrap().contributions[0].base_cost,
            7.0
        );

        document.policy.excluded_patterns = vec!["squat".to_string()];
        assert_eq!(derive_spinal(&document).unwrap().cost, 0.0);

        document.policy.excluded_patterns.clear();
        document.policy.costs.clear();
        document.exercises.get_mut("squat_a").unwrap().spinal_cost = None;
        let unknown = derive_spinal(&document).unwrap();
        assert_eq!(unknown.unknown_cost_exercises, ["squat_a"]);
        assert!(unknown.contributions.is_empty());
    }

    fn returns(count: u64) -> Vec<ReadOnlyHistorySet> {
        // Sessions every 14 days, holding 90% on each return.
        let start = Date::parse_prefix("2026-01-05").unwrap();
        (0..=count)
            .map(|index| {
                let day = start.add_days(14 * i64::try_from(index).unwrap());
                let load = 200.0 * 0.99_f64.powi(i32::try_from(index).unwrap());
                set(index + 1, &format!("s{index}"), &day.iso(), Some(load))
            })
            .collect()
    }

    fn continuity_document(
        date: &str,
        sets: Vec<ReadOnlyHistorySet>,
    ) -> ReadOnlyContinuityDocument {
        let out = canonical(date, &sets);
        ReadOnlyContinuityDocument {
            schema_version: out.schema_version,
            date: date.to_string(),
            sets,
            e1rm_applicable: out.history.e1rm_applicable.clone(),
            max_usable_reps: out.history.e1rm_policy.max_usable_reps,
            tiers: ContinuityTiers::from(&out.settings.modifiers),
            policy: out.history.continuity_policy,
        }
    }

    #[test]
    fn continuity_matches_prepare() {
        for count in [0, 3, 30] {
            let sets = returns(count);
            let prepared = crate::prepare::prepare(&canonical("2027-03-01", &sets)).unwrap();
            let narrow = derive_continuity(&continuity_document("2027-03-01", sets)).unwrap();
            let expected = crate::programme::continuity_band_outcomes(
                &prepared.modifiers.continuity_calibration,
                |band| crate::modifiers::fixed_factor(band, &prepared.settings.modifiers),
            );
            assert_eq!(narrow.bands, expected);
            assert_eq!(
                narrow.n_total,
                prepared.modifiers.continuity_calibration.n_total
            );
        }
    }

    #[test]
    fn continuity_boundary_date_and_parameters() {
        let sets = returns(3);
        let last = sets.last().unwrap().date.clone();
        let through = derive_continuity(&continuity_document(&last, sets.clone())).unwrap();
        assert_eq!(through.n_total, 3);
        let day_before = Date::parse_prefix(&last).unwrap().add_days(-1).iso();
        let before = derive_continuity(&continuity_document(&day_before, sets.clone())).unwrap();
        assert_eq!(before.n_total, 2);
        assert_eq!(
            before.bands.short.status,
            ContinuityBandStatus::Insufficient
        );

        let mut document = continuity_document(&last, sets);
        document.policy.max_gap_days = 13;
        assert_eq!(derive_continuity(&document).unwrap().n_total, 0);
    }

    #[test]
    fn narrow_documents_reject_bad_input() {
        let mut document = continuity_document("2027-01-04", returns(1));
        document.sets[0].is_working_set = false;
        assert!(derive_continuity(&document).is_err());
        let mut document = continuity_document("2027-01-04", returns(1));
        document.date = "soon".to_string();
        assert!(derive_continuity(&document).is_err());
        let baseline = continuity_document("2027-01-04", returns(1));
        for tiers in [
            ContinuityTiers {
                short_gap_days: 0,
                ..baseline.tiers
            },
            ContinuityTiers {
                medium_gap_days: 12,
                ..baseline.tiers
            },
            ContinuityTiers {
                medium_multiplier: 1.5,
                ..baseline.tiers
            },
            ContinuityTiers {
                long_multiplier: 0.0,
                ..baseline.tiers
            },
        ] {
            let mut document = baseline.clone();
            document.tiers = tiers;
            assert!(derive_continuity(&document).is_err(), "{tiers:?}");
        }
        let mut document = spinal_document("2027-01-04", Vec::new());
        document.set_factors.clear();
        assert!(derive_spinal(&document).is_err());

        for run in [
            |json| crate::run_read_only_spinal_json(json).err(),
            |json| crate::run_read_only_continuity_json(json).err(),
        ] {
            let error = run(r#"{"schema_version":999}"#).unwrap();
            assert_eq!(error.error.code(), "unsupported_schema_version");
        }
        let mut value = serde_json::to_value(spinal_document("2027-01-04", Vec::new())).unwrap();
        value["slots"] = serde_json::json!([]);
        assert!(crate::run_read_only_spinal_json(&value.to_string()).is_err());
    }
}

//! Narrow read-only programme and active-injury derivations (issue #145).
//!
//! The input is a slimmed projection of the full session document: only the
//! calendar, undulation, competition and safety blocks the shared `prepare`
//! helpers read. The output carries the core-derived facts only; no selection
//! search runs and the adapter composes every display string.

use serde::{Deserialize, Serialize};

use crate::dates::Date;
use crate::input::{CalendarInput, CompetitionSettings, SafetyInput, UndulationInput};
use crate::prepare::{self, CompetitionWindow};
use crate::ResolveError;

/// Narrow read-only context input (schema v25, issue #145).
///
/// Every block is a projection of the same-named field in the full session
/// input; no field introduces a new policy or owner.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyContextDocument {
    /// Wire schema version; must match `SUPPORTED_SCHEMA_VERSION`.
    pub schema_version: u32,
    /// Session date the context is read as of.
    pub date: String,
    /// Raw block calendar facts used by the block-week and competition helpers.
    pub calendar: CalendarInput,
    /// Raw DUP policy used by the cycle-week lookup.
    pub undulation: UndulationInput,
    /// Competition-window policy (`override_enabled`, `peak_weeks`, `taper_days`).
    pub competition: CompetitionSettings,
    /// Raw safety rows and resolved injury policy.
    pub safety: SafetyInput,
}

/// Core-derived programme and active-injury context (`--context-only`).
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyContextOutput {
    /// Wire schema version echoed from the input document.
    pub schema_version: u32,
    /// Trained block week as of `date`, or `None` before the block starts.
    pub block_week: Option<u32>,
    /// DUP cycle week and scheme plan for `block_week`.
    pub dup: Option<DupContext>,
    /// Competition window: `none`, `peak` or `taper`.
    pub competition_window: String,
    /// Active injury regions in configured order (known-as-of semantics).
    pub active_injury_regions: Vec<String>,
    /// Latest known-as-of back-region reading, including a clean level-0 row.
    pub back_flare: Option<BackFlareContext>,
}

/// DUP cycle week and the scheme plan configured for it.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DupContext {
    /// 1-based week within the DUP cycle.
    pub cycle_week: u32,
    /// Configured per-layer scheme names for `cycle_week`.
    pub plan: Vec<crate::input::UndulationLayer>,
}

/// Latest known-as-of back-region symptom reading.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BackFlareContext {
    /// Reported symptom level (0 is a clean reading).
    pub level: u8,
    /// Lowercase core severity name: `none`, `mild` or `full`.
    pub severity: String,
    /// Declared event date (`logged_on`), not the recording date.
    pub logged_on: String,
}

/// Derive the read-only programme and active-injury context.
///
/// Reuses the shared `prepare` helpers so the block week, DUP cycle/plan,
/// competition window, active regions and known-as-of back-flare row match a
/// full session document. No selection search runs.
///
/// # Errors
/// [`ResolveError::InvalidInput`] when the safety policy or symptom rows fail
/// the shared validation (malformed policy, duplicate ids, invalid dates or
/// levels).
pub fn derive(document: &ReadOnlyContextDocument) -> Result<ReadOnlyContextOutput, ResolveError> {
    let block_week = prepare::block_week(&document.calendar, &document.date);
    let dup = if document.undulation.enabled && document.undulation.cycle_weeks > 0 {
        block_week.and_then(|week| {
            let cycle_week = ((week - 1) % document.undulation.cycle_weeks) + 1;
            document
                .undulation
                .weeks
                .iter()
                .find(|item| item.week == cycle_week)
                .filter(|item| !item.plan.is_empty())
                .map(|item| DupContext {
                    cycle_week,
                    plan: item.plan.clone(),
                })
        })
    } else {
        None
    };

    let window = prepare::competition_window(
        document.calendar.competition_date.as_deref(),
        &document.date,
        document.competition,
    );
    let competition_window = match window {
        CompetitionWindow::None => "none",
        CompetitionWindow::Peak => "peak",
        CompetitionWindow::Taper => "taper",
    }
    .to_string();

    let day = prepare::validate_safety(&document.safety, &document.date)?;
    let mut active_injury_regions = Vec::new();
    for region in &document.safety.injury_regions {
        if !region.signal_enabled {
            continue;
        }
        if let Some(latest) =
            prepare::latest_symptom(&document.safety.symptom_rows, &region.region, day, true)
        {
            let Some(logged) = Date::parse_prefix(&latest.logged_on) else {
                return Err(ResolveError::InvalidInput {
                    message: format!(
                        "symptom log {} has a malformed logged_on date",
                        latest.log_id
                    ),
                });
            };
            if latest.level > 0 && day.days_between(logged) <= i64::from(region.max_entry_age_days)
            {
                active_injury_regions.push(region.region.clone());
            }
        }
    }

    let back_flare = prepare::latest_symptom(
        &document.safety.symptom_rows,
        &document.safety.flare_policy.back_region,
        day,
        true,
    )
    .map(|row| BackFlareContext {
        level: row.level,
        severity: format!(
            "{:?}",
            prepare::severity(row.level, &document.safety.flare_policy)
        )
        .to_lowercase(),
        logged_on: row.logged_on.clone(),
    });

    Ok(ReadOnlyContextOutput {
        schema_version: document.schema_version,
        block_week,
        dup,
        competition_window,
        active_injury_regions,
        back_flare,
    })
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{SymptomRow, UndulationLayer, UndulationWeek};

    fn layer(layer: &str, scheme: &str) -> UndulationLayer {
        UndulationLayer {
            layer: layer.to_string(),
            scheme_name: scheme.to_string(),
        }
    }

    fn document() -> ReadOnlyContextDocument {
        let input = crate::test_support::input();
        ReadOnlyContextDocument {
            schema_version: input.schema_version,
            date: input.session.date,
            calendar: input.calendar,
            undulation: input.undulation,
            competition: input.settings.competition,
            safety: input.safety,
        }
    }

    fn symptom(log_id: u64, logged_on: &str, recorded_on: &str, level: u8) -> SymptomRow {
        SymptomRow {
            log_id,
            region: "low_back".to_string(),
            logged_on: logged_on.to_string(),
            recorded_on: recorded_on.to_string(),
            timing: "morning".to_string(),
            level,
            attributed_session_id: None,
            attributed_exercise_id: None,
            attribution_confidence: None,
        }
    }

    #[test]
    fn rejects_unknown_schema_before_decoding_context_fields() {
        let error = crate::run_read_only_context_json(r#"{"schema_version":999}"#)
            .expect_err("unknown schema must fail closed");
        assert_eq!(error.error.code(), "unsupported_schema_version");
    }

    #[test]
    fn derives_block_week_dup_and_competition_window() {
        let mut doc = document();
        doc.calendar.block_start_date = Some("2026-12-28".to_string());
        doc.calendar.session_dates = vec!["2026-12-28".to_string(), "2027-01-04".to_string()];
        doc.undulation.enabled = true;
        doc.undulation.cycle_weeks = 2;
        doc.undulation.weeks = vec![
            UndulationWeek {
                week: 1,
                plan: vec![layer("main", "strength"), layer("accessory", "accessory")],
            },
            UndulationWeek {
                week: 2,
                plan: vec![layer("main", "maximal"), layer("accessory", "accessory")],
            },
        ];
        doc.calendar.competition_date = Some("2027-01-10".to_string());

        let output = derive(&doc).expect("context derives");
        assert_eq!(output.block_week, Some(2));
        let dup = output.dup.expect("dup cycle");
        assert_eq!(dup.cycle_week, 2);
        assert_eq!(dup.plan[0].layer, "main");
        assert_eq!(dup.plan[0].scheme_name, "maximal");
        assert_eq!(output.competition_window, "taper");

        doc.calendar.competition_date = Some("2027-01-30".to_string());
        let output = derive(&doc).expect("context derives");
        assert_eq!(output.competition_window, "peak");

        doc.competition.override_enabled = false;
        let output = derive(&doc).expect("context derives");
        assert_eq!(output.competition_window, "none");
    }

    #[test]
    fn derives_active_regions_and_known_as_of_back_flare() {
        let mut doc = document();
        let clean = derive(&doc).expect("context derives");
        assert!(clean.active_injury_regions.is_empty());
        assert_eq!(clean.back_flare.expect("back row").level, 0);

        doc.safety
            .symptom_rows
            .push(symptom(2, "2027-01-03", "2027-01-03", 2));
        let output = derive(&doc).expect("context derives");
        assert_eq!(output.active_injury_regions, vec!["low_back".to_string()]);
        let flare = output.back_flare.expect("back row");
        assert_eq!(flare.level, 2);
        assert_eq!(flare.severity, "full");
        assert_eq!(flare.logged_on, "2027-01-03");

        // A reading recorded after the context date is not known as of that date.
        doc.safety
            .symptom_rows
            .push(symptom(3, "2027-01-04", "2027-01-05", 3));
        let output = derive(&doc).expect("context derives");
        assert_eq!(output.active_injury_regions, vec!["low_back".to_string()]);
        assert_eq!(output.back_flare.expect("back row").level, 2);
    }
}

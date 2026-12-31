//! Narrow read-only programme and active-injury derivations (issue #145).

use serde::{Deserialize, Serialize};

use crate::dates::Date;
use crate::input::{CalendarInput, CompetitionSettings, SafetyInput, UndulationInput};
use crate::prepare::{self, CompetitionWindow};
use crate::ResolveError;

#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyContextDocument {
    pub schema_version: u32,
    pub date: String,
    pub calendar: CalendarInput,
    pub undulation: UndulationInput,
    pub competition: CompetitionSettings,
    pub safety: SafetyInput,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReadOnlyContextOutput {
    pub schema_version: u32,
    pub block_week: Option<u32>,
    pub dup: Option<DupContext>,
    pub competition_window: String,
    pub active_injury_regions: Vec<String>,
    pub back_flare: Option<BackFlareContext>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DupContext {
    pub cycle_week: u32,
    pub plan: Vec<crate::input::UndulationLayer>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct BackFlareContext {
    pub level: u8,
    pub severity: String,
    pub logged_on: String,
}

pub fn derive(
    document: &ReadOnlyContextDocument,
) -> Result<ReadOnlyContextOutput, ResolveError> {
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
        if let Some(latest) = prepare::latest_symptom(
            &document.safety.symptom_rows,
            &region.region,
            day,
            true,
        ) {
            let logged =
                Date::parse_prefix(&latest.logged_on).expect("validated symptom date");
            if latest.level > 0
                && day.days_between(logged) <= i64::from(region.max_entry_age_days)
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
mod tests {
    #[test]
    fn rejects_unknown_schema_before_decoding_context_fields() {
        let error = crate::run_read_only_context_json(r#"{"schema_version":999}"#)
            .expect_err("unknown schema must fail closed");
        assert_eq!(error.error.code(), "unsupported_schema_version");
    }
}

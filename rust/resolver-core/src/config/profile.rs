//! Saved settings changes: which row applies, old saved forms, and the merge over the defaults.

use super::node::Node;
use super::problem::Problems;
use super::settings::{Classification, SettingDefinition};
use super::{checks, Saving, SettingsRow};
use serde::Serialize;
use serde_json::{Map, Value};

/// Where an error about a saved setting is reported.
pub(crate) const PROFILE: &str = "settings_profile";
const BUDGET: &str = "budget";
const GUARD: &str = "recovery_guard.override";
const TOP_SET_MODE: &str = "resolver.top_set.mode";
/// A setting that no longer exists (issue #125). Saved rows are never rewritten, so an old row
/// may still hold it.
const RETIRED: &str = "deload.scheduled.anchor_required";
/// Derived from the target rows, never stored as an override.
const BUDGET_TOTALS: [&str; 2] = ["weekly_total", "weekly_total_effective"];

/// The settings in force on one date.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ResolvedSettings {
    pub profile_id: Option<i64>,
    pub effective_from: Option<String>,
    /// The first later date on which another saved row takes over, so a host can keep this
    /// result for every date before it.
    pub applies_until: Option<String>,
    /// The saved changes, with old forms brought up to date.
    pub overrides: Map<String, Value>,
    /// Every setting's value: the saved change, else the default.
    pub values: Map<String, Value>,
}

/// The newest row on or before the date.
fn row_for<'a>(rows: &'a [SettingsRow], on_date: &str) -> Option<&'a SettingsRow> {
    // A row about to be saved has no id yet and is newer than every stored one.
    rows.iter()
        .filter(|row| row.effective_from.as_str() <= on_date)
        .max_by_key(|row| {
            (
                row.effective_from.as_str(),
                row.profile_id.unwrap_or(i64::MAX),
            )
        })
}

pub(crate) fn resolve(
    rows: &[SettingsRow],
    on_date: &str,
    saving: Option<Saving>,
    definitions: &[SettingDefinition],
    problems: &mut Problems,
) -> ResolvedSettings {
    let row = row_for(rows, on_date);
    let stored = match row.map(|row| &row.overrides) {
        Some(Value::Object(table)) => table.clone(),
        None => Map::new(),
        Some(_) => {
            problems.push(PROFILE, "", "settings_profile overrides must be an object");
            Map::new()
        }
    };
    let mut overrides = bring_up_to_date(stored, saving.is_some(), problems);
    let mut values: Map<String, Value> = definitions
        .iter()
        .map(|definition| (definition.key.clone(), value_in_use(definition)))
        .collect();
    for (key, value) in &overrides {
        if key == BUDGET {
            continue;
        }
        let Some(definition) = definitions.iter().find(|definition| definition.key == *key) else {
            problems.push(PROFILE, key, format!("unknown settings key '{key}'"));
            continue;
        };
        if let Err(message) = definition.check(value) {
            problems.push(PROFILE, key, message);
            continue;
        }
        if saving.is_some_and(|saving| !saving.guarded_confirmed)
            && definition.classification == Classification::GuardedSafety
        {
            problems.push(
                PROFILE,
                key,
                format!("{key} is guarded safety and needs confirmation"),
            );
        }
        values.insert(key.clone(), value.clone());
    }
    match overrides.get_mut(BUDGET) {
        Some(Value::Object(budget)) => {
            for total in BUDGET_TOTALS {
                budget.shift_remove(total);
            }
        }
        Some(_) if saving.is_some() => {
            problems.push(PROFILE, BUDGET, "budget override must be an object");
        }
        _ => {}
    }
    if saving.is_some() && problems.is_empty() {
        checks::before_saving(&overrides, problems);
    }
    ResolvedSettings {
        profile_id: row.and_then(|row| row.profile_id),
        effective_from: row.map(|row| row.effective_from.clone()),
        applies_until: rows
            .iter()
            .map(|row| row.effective_from.as_str())
            .filter(|from| *from > on_date)
            .min()
            .map(str::to_string),
        overrides,
        values,
    }
}

/// The default as plans record it. The spinal cap is a number of load units; it has always been
/// recorded as a decimal.
fn value_in_use(definition: &SettingDefinition) -> Value {
    let mut value = definition.default.clone();
    if definition.key == checks::SPINAL {
        if let Some(cap) = value.get("cap").and_then(Value::as_f64) {
            value["cap"] = cap.into();
        }
    }
    value
}

/// Apply the rewrites that every read of an old saved row needs. A new save may not use a retired
/// value or setting, so those stay for the checks to refuse.
fn bring_up_to_date(
    mut overrides: Map<String, Value>,
    saving: bool,
    problems: &mut Problems,
) -> Map<String, Value> {
    if !saving {
        if let Some(mode) = overrides.get_mut(TOP_SET_MODE) {
            match mode.as_str() {
                Some("ask") => *mode = "off".into(),
                Some("on") => *mode = "required".into(),
                _ => {}
            }
        }
        overrides.shift_remove(RETIRED);
    }
    if let Some(Value::Object(guard)) = overrides.get_mut(GUARD) {
        days_from_hours(guard, problems);
    }
    overrides
}

/// An old guard row counts its windows in hours. Whole days, rounded up, is how those hours were
/// always applied, so the dates do not move.
fn days_from_hours(guard: &mut Map<String, Value>, problems: &mut Problems) {
    let Some(hours) = guard.get("windows_hours").cloned() else {
        return;
    };
    if guard.contains_key("windows_days") {
        problems.push(
            PROFILE,
            GUARD,
            "recovery_guard.override must use windows_days or legacy windows_hours, not both",
        );
        return;
    }
    let converted: Option<Map<String, Value>> = hours.as_object().and_then(|hours| {
        hours
            .iter()
            .map(|(name, value)| {
                let value = value.as_u64().filter(|value| *value >= 1)?;
                Some((name.clone(), value.div_ceil(24).into()))
            })
            .collect()
    });
    guard.shift_remove("windows_hours");
    match converted {
        Some(days) => {
            guard.insert("windows_days".to_string(), Value::Object(days));
        }
        None => problems.push(
            PROFILE,
            GUARD,
            "recovery-guard windows_hours must be a map of positive integers",
        ),
    }
}

/// A resolved setting as a readable node.
pub(crate) fn setting<'a>(values: &'a Map<String, Value>, key: &str) -> Node<'a> {
    Node::new(PROFILE, key, values.get(key))
}

//! Checks that a single setting's type and range cannot make: several settings together, and the
//! inside of a table or list.

use super::load_adjustment;
use super::problem::Problems;
use super::profile::{setting, PROFILE};
use super::settings::is_integer;
use serde_json::{Map, Value};

pub(crate) const SPINAL: &str = "spinal.override";
const GUARD: &str = "recovery_guard.override";
const SCOPE_CONFIDENCES: &str = "deload.reactive.local.scope_confidences";
/// The windows the recovery guard knows how to apply.
pub(crate) const GUARD_WINDOWS: [&str; 5] = [
    "upper",
    "unknown",
    "lower_2rm_5rm",
    "lower_1rm",
    "active_back_symptom",
];
/// How sure the athlete was when naming the lift that caused a symptom.
pub(crate) const CONFIDENCES: [&str; 3] = ["possible", "likely", "strong"];
/// The effort range a working set may be prescribed in (DEC-RIR-06).
const ALLOWED_RIR: std::ops::RangeInclusive<i64> = 0..=4;

/// Everything a save must pass. Reading an older row does not repeat these, so a row saved
/// before a check existed still opens on the settings page.
pub(crate) fn before_saving(
    overrides: &Map<String, Value>,
    values: &Map<String, Value>,
    problems: &mut Problems,
) {
    let changed = |prefix: &str| overrides.keys().any(|key| key.starts_with(prefix));
    if let Some(value) = overrides.get(SPINAL) {
        spinal(value, problems);
    }
    if let Some(value) = overrides.get(GUARD) {
        guard(value, problems);
    }
    if changed("vbt.") {
        vbt(values, problems);
    }
    if changed("load_adjustment.") || changed("injuries.load_ceiling.") {
        load_adjustment::read(
            &|name| setting(values, &format!("load_adjustment.{name}")),
            problems,
        );
    }
    if changed("injuries.") {
        injuries(values, problems);
    }
    if overrides.contains_key(SCOPE_CONFIDENCES) {
        scope_confidences(values, problems);
    }
}

fn spinal(value: &Value, problems: &mut Problems) {
    match value.get("cap") {
        None | Some(Value::Null) => {}
        Some(cap) if cap.as_f64().is_some_and(|cap| cap > 0.0) => {}
        Some(_) => problems.push(PROFILE, SPINAL, "spinal cap must be positive"),
    }
    let numbers = |costs: &Value| {
        costs.is_null()
            || costs
                .as_object()
                .is_some_and(|costs| costs.values().all(Value::is_number))
    };
    if !value.get("costs").is_none_or(numbers) {
        problems.push(PROFILE, SPINAL, "spinal costs must be a map of numbers");
    }
}

fn guard(value: &Value, problems: &mut Problems) {
    let mut push = |message: String| problems.push(PROFILE, GUARD, message);
    let fields = value.as_object().into_iter().flatten();
    let unknown: Vec<&str> = fields
        .map(|(name, _)| name.as_str())
        .filter(|name| {
            !["lookback_days", "active_back_symptom_days", "windows_days"].contains(name)
        })
        .collect();
    if !unknown.is_empty() {
        push(format!(
            "recovery_guard.override has unsupported keys: {}",
            unknown.join(", ")
        ));
    }
    for (name, label, minimum) in [
        ("lookback_days", "lookback", 1),
        ("active_back_symptom_days", "symptom window", 0),
    ] {
        match value.get(name) {
            Some(days) if !is_integer(days) => {
                push(format!("recovery-guard {label} must be an integer"));
            }
            Some(days) if days.as_i64().is_some_and(|days| days < minimum) => {
                push(format!("recovery-guard {label} must be at least {minimum}"));
            }
            _ => {}
        }
    }
    let windows = value
        .get("windows_days")
        .filter(|windows| !windows.is_null());
    let Some(windows) = windows else {
        return;
    };
    let positive = windows.as_object().filter(|windows| {
        windows
            .values()
            .all(|days| days.as_u64().is_some_and(|days| days >= 1))
    });
    let Some(windows) = positive else {
        push("recovery-guard windows must be a map of positive integer days".to_string());
        return;
    };
    let unknown: Vec<&str> = windows
        .keys()
        .map(String::as_str)
        .filter(|name| !GUARD_WINDOWS.contains(name))
        .collect();
    if !unknown.is_empty() {
        push(format!(
            "recovery_guard.override windows_days has unsupported keys: {}",
            unknown.join(", ")
        ));
    }
}

/// The velocity settings that only make sense together.
pub(crate) fn vbt(values: &Map<String, Value>, problems: &mut Problems) {
    let number = |key: &str| values.get(key).and_then(Value::as_f64).unwrap_or(f64::NAN);
    let mut require = |holds: bool, key: &str, message: &str| {
        if !holds {
            problems.push(PROFILE, key, message);
        }
    };
    require(
        number("vbt.load_median_fallback_fraction") >= number("vbt.load_extrapolation_fraction"),
        "vbt.load_median_fallback_fraction",
        "vbt.load_median_fallback_fraction must be at least vbt.load_extrapolation_fraction",
    );
    require(
        number("vbt.reps_min") <= number("vbt.reps_max"),
        "vbt.reps_min",
        "vbt.reps_min must be positive and not exceed vbt.reps_max",
    );
    require(
        number("vbt.fit_rir_low") <= number("vbt.fit_rir_high"),
        "vbt.fit_rir_low",
        "vbt fit RIR band must lie inside the working scale 0..5",
    );
    let (low, high) = (number("vbt.target_rir_low"), number("vbt.target_rir_high"));
    require(
        low <= high
            && low >= as_number(*ALLOWED_RIR.start())
            && high <= as_number(*ALLOWED_RIR.end()),
        "vbt.target_rir_low",
        &format!(
            "vbt.target_rir_low..high must be an ordered band inside RIR {}-{}, got {low}-{high}",
            ALLOWED_RIR.start(),
            ALLOWED_RIR.end(),
        ),
    );
}

#[allow(clippy::cast_precision_loss)] // RIR bounds are single digits.
fn as_number(value: i64) -> f64 {
    value as f64
}

/// The mild/full boundary must split the 0-3 symptom scale with no gap.
pub(crate) fn injuries(values: &Map<String, Value>, problems: &mut Problems) {
    const MILD: &str = "injuries.flare_severity.mild_max_level";
    let mild = setting(values, MILD).integer(problems);
    let full = setting(values, "injuries.flare_severity.full_min_level").integer(problems);
    if mild < 1 || full != mild + 1 || full > 3 {
        problems.push(
            PROFILE,
            MILD,
            format!(
                "injuries.flare_severity must split the symptom scale with no gap, got \
                 mild_max_level={mild} full_min_level={full}"
            ),
        );
    }
}

pub(crate) fn scope_confidences(
    values: &Map<String, Value>,
    problems: &mut Problems,
) -> Vec<String> {
    let node = setting(values, SCOPE_CONFIDENCES);
    let listed: Vec<String> = node
        .items(problems)
        .iter()
        .map(|item| item.text(problems).trim().to_lowercase())
        .collect();
    let repeated = (1..listed.len()).any(|index| listed[..index].contains(&listed[index]));
    if listed.is_empty() {
        node.problem(
            problems,
            "deload reactive.local.scope_confidences must be a non-empty list",
        );
    } else if repeated
        || listed
            .iter()
            .any(|name| !CONFIDENCES.contains(&name.as_str()))
    {
        node.problem(
            problems,
            format!(
                "deload reactive.local.scope_confidences must be distinct values from {}",
                super::text::choices(&CONFIDENCES.map(str::to_string))
            ),
        );
    }
    listed
}

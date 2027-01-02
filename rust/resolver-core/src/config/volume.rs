//! Weekly volume: the ledger, the landmarks and the budget targets they are judged by.

use super::documents::Documents;
use super::node::Node;
use super::problem::Problems;
use super::profile::{setting, PROFILE};
use serde::Serialize;
use serde_json::{Map, Value};

/// Sets added or credited per group, in document order. Accumulation follows this order.
type GroupNumbers = Map<String, Value>;

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct VolumePolicy {
    pub window_weeks: i64,
    pub ledger_coverage: String,
    pub set_accounting: String,
    /// Group -> other group -> credit per set.
    pub indirect_by_group: Map<String, Value>,
    /// Group -> `[mev, mav_low, mav_high, mrv]`.
    pub landmarks: Map<String, Value>,
    pub apply_mrv_cap: bool,
    /// Every group of the weekly targets, in their order.
    pub ledger_keys: Vec<String>,
    /// The groups that have landmarks, in the same order.
    pub managed_keys: Vec<String>,
    pub under_mev_enabled: bool,
    pub under_mev_weeks: i64,
    pub under_mev_add_sets: i64,
    pub top_up_allow_main: bool,
    /// Movement pattern -> the group its sets count under.
    pub pattern_volume_keys: Map<String, Value>,
}

/// The budget fields used while the core builds plans. Trimming, top-ups, compensation, drops
/// and session caps belong to the flag-off resolver (#156) and are not read here.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct BudgetTargets {
    pub weekly_target: GroupNumbers,
    pub weekly_target_effective: GroupNumbers,
    pub tolerance: f64,
    pub band_min: f64,
    pub set_seconds: f64,
    pub warmup_estimate_minutes: f64,
}

/// The volume document with the athlete's local overlay merged in.
pub(crate) fn document(documents: Documents) -> Value {
    let mut merged = documents.0.get("volume").cloned().unwrap_or(Value::Null);
    if let Some(local) = documents.0.get("volume_local") {
        merge(&mut merged, local);
    }
    merged
}

fn merge(base: &mut Value, extra: &Value) {
    let (Value::Object(base), Value::Object(extra)) = (base, extra) else {
        return;
    };
    for (key, value) in extra {
        match base.get_mut(key) {
            Some(existing) if existing.is_object() && value.is_object() => merge(existing, value),
            _ => {
                base.insert(key.clone(), value.clone());
            }
        }
    }
}

const LANDMARKS: [&str; 4] = ["mev", "mav_low", "mav_high", "mrv"];

pub(crate) fn read(
    document: &Node,
    indirect: &Node,
    patterns: &Node,
    groups: &[String],
    overrides: &Map<String, Value>,
    values: &Map<String, Value>,
    problems: &mut Problems,
) -> VolumePolicy {
    let (ledger_keys, managed_keys) = ledger(document, problems);
    let value = |key: &str| setting(values, key);
    VolumePolicy {
        window_weeks: document.at("window_weeks").integer_from(problems, 1),
        ledger_coverage: value("volume.ledger.coverage").text(problems),
        set_accounting: value("volume.ledger.set_accounting").text(problems),
        indirect_by_group: credits(indirect, problems),
        landmarks: landmarks(document, groups, overrides, problems),
        apply_mrv_cap: value("volume.apply_mrv_cap").boolean(problems),
        ledger_keys,
        managed_keys,
        under_mev_enabled: value("volume.under_mev.enabled").boolean(problems),
        under_mev_weeks: value("volume.under_mev.weeks").integer(problems),
        under_mev_add_sets: value("volume.under_mev.add_sets").integer(problems),
        top_up_allow_main: value("volume.top_up.allow_main_top_up").boolean(problems),
        pattern_volume_keys: pattern_keys(patterns, problems),
    }
}

/// The ledger groups are those of the weekly targets; landmarks name the managed ones.
fn ledger(document: &Node, problems: &mut Problems) -> (Vec<String>, Vec<String>) {
    let names = |at: &Node, problems: &mut Problems| -> Vec<String> {
        let names: Vec<String> = at
            .entries(problems)
            .into_iter()
            .map(|(name, _)| name)
            .collect();
        if at.exists() && names.is_empty() || names.iter().any(String::is_empty) {
            at.problem(problems, "must name at least one group and no empty one");
        }
        names
    };
    let keys = names(&document.at("budget").at("weekly_target"), problems);
    let landmarks_at = document.at("landmarks");
    let landmarks = names(&landmarks_at, problems);
    let unknown: Vec<&str> = landmarks
        .iter()
        .map(String::as_str)
        .filter(|group| !keys.iter().any(|key| key == group))
        .collect();
    if !unknown.is_empty() {
        landmarks_at.problem(
            problems,
            format!("not in budget.weekly_target: {}", unknown.join(", ")),
        );
    }
    let managed = keys
        .iter()
        .filter(|key| landmarks.contains(key))
        .cloned()
        .collect();
    (keys, managed)
}

fn landmarks(
    document: &Node,
    groups: &[String],
    overrides: &Map<String, Value>,
    problems: &mut Problems,
) -> Map<String, Value> {
    let mut found: Vec<(String, [f64; 4])> = Vec::new();
    for (group, body) in document.at("landmarks").entries(problems) {
        let range = body.at("mav").items(problems);
        if body.at("mav").exists() && range.len() != 2 {
            body.at("mav").problem(problems, "must be a pair");
        }
        let mut bound = |index: usize| range.get(index).map_or(0.0, |item| item.number(problems));
        let (low, high) = (bound(0), bound(1));
        found.push((
            group,
            [
                body.at("mev").number(problems),
                low,
                high,
                body.at("mrv").number(problems),
            ],
        ));
    }
    for group in groups {
        for (index, name) in LANDMARKS.iter().enumerate() {
            let key = format!("volume.landmarks.{group}.{name}");
            let Some(value) = overrides.get(&key) else {
                continue;
            };
            let value = Node::new(PROFILE, key, Some(value)).number(problems);
            if !found.iter().any(|(known, _)| known == group) {
                found.push((group.clone(), [0.0; 4]));
            }
            for (_, landmark) in found.iter_mut().filter(|(known, _)| known == group) {
                landmark[index] = value;
            }
        }
    }
    found
        .into_iter()
        .map(|(group, landmark)| (group, landmark.to_vec().into()))
        .collect()
}

fn numbers(at: &Node, problems: &mut Problems) -> GroupNumbers {
    at.entries(problems)
        .iter()
        .map(|(group, node)| (group.clone(), node.number(problems).into()))
        .collect()
}

/// A checkout without the indirect document gives no indirect credit.
fn credits(indirect: &Node, problems: &mut Problems) -> Map<String, Value> {
    let by_group = indirect.at("by_group");
    if !by_group.exists() {
        return Map::new();
    }
    by_group
        .entries(problems)
        .iter()
        .map(|(group, targets)| {
            let credit = if targets.exists() {
                numbers(targets, problems)
            } else {
                Map::new()
            };
            (group.clone(), Value::Object(credit))
        })
        .collect()
}

fn pattern_keys(patterns: &Node, problems: &mut Problems) -> Map<String, Value> {
    patterns
        .at("patterns")
        .entries(problems)
        .iter()
        .map(|(pattern, entry)| {
            let node = entry.at("volume_key");
            let key = node.text(problems).trim().to_string();
            if node.exists() && key.is_empty() {
                node.problem(problems, "must not be empty");
            }
            (pattern.clone(), key.into())
        })
        .collect()
}

/// Read the budget targets with the saved budget changes over them. A saved change may move a
/// target but not add, remove or reorder a group.
pub(crate) fn budget(
    document: &Value,
    ledger_keys: &[String],
    overrides: &Map<String, Value>,
    problems: &mut Problems,
) -> BudgetTargets {
    let mut body = document.get("budget").cloned().unwrap_or(Value::Null);
    if let Some(saved) = overrides.get("budget") {
        merge(&mut body, saved);
    }
    let body = Node::new("volume", "budget", Some(&body));
    let mut targets = |name: &str, in_order: bool| {
        let at = body.at(name);
        let targets = numbers(&at, problems);
        let same = if in_order {
            targets.keys().eq(ledger_keys.iter())
        } else {
            targets.len() == ledger_keys.len()
                && ledger_keys.iter().all(|key| targets.contains_key(key))
        };
        if at.exists() && !same {
            at.problem(problems, "must cover exactly the configured volume groups");
        }
        if targets
            .values()
            .any(|sets| sets.as_f64().is_some_and(|sets| sets < 0.0))
        {
            at.problem(problems, "volume budget targets must be non-negative");
        }
        targets
    };
    let weekly_target = targets("weekly_target", true);
    let weekly_target_effective = targets("weekly_target_effective", false);
    let mut number = |name: &str, allowed: fn(f64) -> bool, message: &str| {
        let at = body.at(name);
        let value = at.number(problems);
        if at.exists() && !allowed(value) {
            at.problem(problems, message);
        }
        value
    };
    BudgetTargets {
        weekly_target,
        weekly_target_effective,
        tolerance: number(
            "tolerance",
            |value| (0.0..=1.0).contains(&value),
            "volume budget tolerance must be between 0 and 1",
        ),
        band_min: number(
            "band_min",
            |value| value >= 0.0,
            "volume budget band_min must be non-negative",
        ),
        set_seconds: number(
            "set_seconds",
            |value| value > 0.0,
            "volume budget set_seconds must be positive",
        ),
        warmup_estimate_minutes: number(
            "warmup_estimate_minutes",
            |value| value >= 0.0,
            "volume budget warm-up estimate must be non-negative",
        ),
    }
}

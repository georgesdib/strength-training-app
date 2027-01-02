//! One row per exercise: what it is, and everything configured about it.

use super::demands::Demands;
use super::documents::Documents;
use super::node::Node;
use super::patterns::Patterns;
use super::problem::Problems;
use super::rules;
use crate::dates::Date;
use crate::input::{DemandLevel, RirWindow, SelectionTax};
use serde::Serialize;
use serde_json::{Map, Value};
use std::collections::{BTreeMap, BTreeSet};

/// The places in a session an exercise can be chosen for, and the role of a collection.
pub(crate) const SESSION_ROLES: [&str; 4] = ["primary", "support", "accessory", "power"];

/// An exercise. The fields of `exercises/taxonomy.v1.yaml` keep their names; the others come
/// from the documents named beside them. Nothing here depends on a saved setting.
#[derive(Debug, Clone, PartialEq, Serialize)]
#[allow(clippy::struct_excessive_bools)] // Independent properties.
pub struct Exercise {
    pub id: String,
    pub display: String,
    /// Names the training log uses for it.
    pub log_names: Vec<String>,
    pub pattern: Option<String>,
    /// The weekly volume group its sets count under (`patterns`).
    pub volume_target_key: Option<String>,
    pub session_roles: Vec<String>,
    pub primary_muscles: Vec<String>,
    pub main_lift: bool,
    pub primary_compound: bool,
    pub loadable: bool,
    pub time_based: bool,
    pub bodyweight_type: bool,
    pub direct_erector: bool,
    pub high_fatigue_spinal: bool,
    /// The taxonomy's own cost. The cost in the spinal rule or a saved change replaces it.
    pub spinal_cost: Option<f64>,
    /// High-fatigue work outside the patterns the spinal rule leaves out (`programme_rules`).
    pub counts_toward_spinal_cap: bool,
    pub vbt_family: Option<String>,
    /// Whether an estimated one-rep maximum means anything for it.
    pub e1rm_applicable: bool,
    /// The exercise whose history this one's sets also count as.
    pub history_equivalent_of: Option<String>,
    pub rep_semantics: Option<String>,
    /// Every property that is true, by name. Injury links match on these.
    pub taxonomy_flags: Vec<String>,
    /// Absent when nobody rated it (`selection_tax`). Never read as cheap.
    pub selection_tax: Option<SelectionTax>,
    /// Level per dimension (`exercise_demands`); unrated dimensions are `unknown`.
    pub demands: BTreeMap<String, DemandLevel>,
    /// 1 to 3 from the local muscular demand and the compound flag (`role_quality`).
    pub stimulus_rating: Option<i32>,
    /// The effort window PRG-RIR-001 allows (`programme_rules`).
    pub rir_window: Option<RirWindow>,
    /// The smallest load step (`thresholds`).
    pub rounding_increment_kg: f64,
}

/// What the other documents say per exercise.
pub(crate) struct Ratings<'a> {
    pub(crate) patterns: &'a Patterns,
    pub(crate) demands: &'a Demands,
    pub(crate) stimulus_rubric: &'a BTreeMap<String, i32>,
}

/// Every exercise in document order, which decides which of two equal log names wins.
pub(crate) fn read(
    documents: Documents,
    ids: &BTreeSet<String>,
    ratings: &Ratings,
    problems: &mut Problems,
) -> Vec<Exercise> {
    let taxes = taxes(
        &Node::new(
            "selection_tax",
            "",
            documents.required("selection_tax", problems),
        ),
        ids,
        problems,
    );
    let steps = Steps::read(documents, ids, problems);
    let windows = Windows::read(documents, ids, problems);
    let excluded = excluded_patterns(documents, ids, problems);
    let taxonomy = Node::new("taxonomy", "", documents.0.get("taxonomy"));
    let mut exercises = Vec::new();
    for (id, at) in taxonomy.at("entities").entries(problems) {
        let listed = |name: &str, problems: &mut Problems| {
            let at = at.at(name);
            if at.exists() {
                at.distinct_names(problems)
            } else {
                Vec::new()
            }
        };
        let flag = |name: &str, problems: &mut Problems| at.at(name).flag(problems);
        let pattern = at.at("pattern").optional_name(problems);
        let primary_compound = flag("primary_compound", problems);
        let loadable = at.at("loadable").boolean(problems);
        let time_based = flag("time_based", problems);
        let bodyweight_type = flag("bodyweight_type", problems);
        let high_fatigue_spinal = flag("high_fatigue_spinal", problems);
        let e1rm_at = at.at("e1rm_applicable");
        let session_roles = listed("session_roles", problems);
        for role in &session_roles {
            if !SESSION_ROLES.contains(&role.as_str()) {
                at.at("session_roles").problem(
                    problems,
                    format!("'{role}' is not one of {}", SESSION_ROLES.join(", ")),
                );
            }
        }
        let history_at = at.at("history_equivalent_of");
        let history_equivalent_of = history_at.optional_name(problems);
        if let Some(other) = &history_equivalent_of {
            known(&history_at, other, ids, problems);
        }
        // Both are shown and matched exactly as written, with any space around them.
        let display_at = at.at("display");
        let names_at = at.at("log_names");
        let log_names = if names_at.exists() {
            names_at.texts(problems)
        } else {
            Vec::new()
        };
        let demands = ratings.demands.levels(&id);
        let spinal_at = at.at("spinal_cost");
        exercises.push(Exercise {
            display: if display_at.exists() {
                display_at.text(problems)
            } else {
                id.clone()
            },
            log_names,
            volume_target_key: pattern
                .as_deref()
                .and_then(|pattern| ratings.patterns.volume_key(pattern)),
            session_roles,
            primary_muscles: listed("primary_muscles", problems),
            main_lift: flag("main_lift", problems),
            direct_erector: flag("direct_erector", problems),
            spinal_cost: spinal_at.exists().then(|| spinal_at.number(problems)),
            counts_toward_spinal_cap: high_fatigue_spinal
                && !pattern.as_ref().is_some_and(|name| excluded.contains(name)),
            vbt_family: at.at("vbt_family").optional_name(problems),
            e1rm_applicable: if e1rm_at.exists() {
                e1rm_at.boolean(problems)
            } else {
                loadable && !time_based && !bodyweight_type
            },
            rep_semantics: at.at("rep_semantics").optional_name(problems),
            taxonomy_flags: true_properties(&at),
            selection_tax: taxes.get(&id).copied(),
            stimulus_rating: stimulus(&demands, primary_compound, ratings.stimulus_rubric),
            rir_window: windows.for_exercise(&id),
            rounding_increment_kg: steps.for_exercise(&id),
            pattern,
            primary_compound,
            loadable,
            time_based,
            bodyweight_type,
            high_fatigue_spinal,
            history_equivalent_of,
            demands,
            id,
        });
    }
    exercises
}

/// Report a name that no exercise has.
pub(crate) fn known(at: &Node, id: &str, ids: &BTreeSet<String>, problems: &mut Problems) {
    if !ids.contains(id) {
        at.problem(
            problems,
            format!("'{id}' is not an exercise in the taxonomy"),
        );
    }
}

fn true_properties(exercise: &Node) -> Vec<String> {
    let fields = exercise.value().and_then(Value::as_object);
    let mut names: Vec<String> = fields
        .into_iter()
        .flatten()
        .filter(|(_, value)| **value == Value::Bool(true))
        .map(|(name, _)| name.clone())
        .collect();
    names.sort();
    names
}

fn taxes(
    document: &Node,
    ids: &BTreeSet<String>,
    problems: &mut Problems,
) -> BTreeMap<String, SelectionTax> {
    let mut taxes = BTreeMap::new();
    for (id, row) in document.at("exercises").entries(problems) {
        known(&row, &id, ids, problems);
        let mut axis = |name: &str| {
            let at = row.at(name);
            let value = at.integer(problems);
            if at.exists() && !(1..=3).contains(&value) {
                at.problem(problems, "must be 1 (low), 2 or 3 (high)");
            }
            u8::try_from(value).unwrap_or_default()
        };
        let tax = SelectionTax {
            axial: axis("axial"),
            systemic: axis("systemic"),
            skill: axis("skill"),
            rom: axis("rom"),
        };
        taxes.insert(id, tax);
    }
    taxes
}

/// Load steps: one for every exercise, and exceptions.
struct Steps {
    usual: f64,
    own: BTreeMap<String, f64>,
}

impl Steps {
    fn read(documents: Documents, ids: &BTreeSet<String>, problems: &mut Problems) -> Self {
        let document = documents.required("thresholds", problems);
        let load = Node::new("thresholds", "", document).at("load");
        let step = |at: &Node, problems: &mut Problems| {
            let value = at.number(problems);
            if at.exists() && value <= 0.0 {
                at.problem(problems, "must be above zero");
            }
            value
        };
        let usual = step(&load.at("increment_kg"), problems);
        let mut own = BTreeMap::new();
        for (id, at) in load.at("per_exercise_increment_kg").entries(problems) {
            known(&at, &id, ids, problems);
            own.insert(id, step(&at, problems));
        }
        Self { usual, own }
    }

    fn for_exercise(&self, id: &str) -> f64 {
        self.own.get(id).copied().unwrap_or(self.usual)
    }
}

/// PRG-RIR-001: the allowed effort per exercise.
struct Windows {
    usual: Option<RirWindow>,
    own: BTreeMap<String, RirWindow>,
}

impl Windows {
    fn read(documents: Documents, ids: &BTreeSet<String>, problems: &mut Problems) -> Self {
        let parameters = rules::parameters(documents, "PRG-RIR-001", problems);
        let window = |at: &Node, problems: &mut Problems| {
            let window = RirWindow {
                min: at.at("min").working_rir(problems),
                max: at.at("max").working_rir(problems),
            };
            if window.min > window.max {
                at.problem(problems, "min must not exceed max");
            }
            window
        };
        let usual_at = parameters.at("default_rir");
        let own_at = parameters.at("per_exercise_rir");
        let mut own = BTreeMap::new();
        if own_at.exists() {
            for (id, at) in own_at.entries(problems) {
                known(&at, &id, ids, problems);
                own.insert(id, window(&at, problems));
            }
        }
        Self {
            usual: usual_at.exists().then(|| window(&usual_at, problems)),
            own,
        }
    }

    fn for_exercise(&self, id: &str) -> Option<RirWindow> {
        self.own.get(id).copied().or(self.usual)
    }
}

/// The patterns PRG-SPINE-001 never counts. Its costs must name exercises too.
fn excluded_patterns(
    documents: Documents,
    ids: &BTreeSet<String>,
    problems: &mut Problems,
) -> Vec<String> {
    let parameters = rules::parameters(documents, "PRG-SPINE-001", problems);
    for (id, at) in parameters.at("costs").entries(problems) {
        known(&at, &id, ids, problems);
    }
    parameters.at("excluded_patterns").distinct_names(problems)
}

fn stimulus(
    demands: &BTreeMap<String, DemandLevel>,
    compound: bool,
    rubric: &BTreeMap<String, i32>,
) -> Option<i32> {
    let class = match (demands.get("local_muscular")?, compound) {
        (DemandLevel::High, true) => "high_compound",
        (DemandLevel::High, false) => "high_isolation",
        (DemandLevel::Moderate, true) => "moderate_compound",
        (DemandLevel::Moderate, false) => "moderate_isolation",
        (DemandLevel::Low, _) => "low",
        (DemandLevel::Unknown, _) => return None,
    };
    rubric.get(class).copied()
}

/// How a name in the training log finds its exercise. The host matches names, because the rules
/// are regular expressions; the core checks what they point at.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct NameRules {
    /// Exact names, tried first.
    pub alias_overrides: Vec<Map<String, Value>>,
    /// Expressions tried last, in order.
    pub classification_patterns: Vec<Map<String, Value>>,
}

pub(crate) fn name_rules(
    documents: Documents,
    ids: &BTreeSet<String>,
    problems: &mut Problems,
) -> NameRules {
    let taxonomy = Node::new("taxonomy", "", documents.0.get("taxonomy"));
    let exercise = |at: &Node, problems: &mut Problems| {
        let id = at.name(problems);
        if !id.is_empty() {
            known(at, &id, ids, problems);
        }
    };
    let listed = |name: &str, problems: &mut Problems| {
        let at = taxonomy.at(name);
        if at.exists() {
            at.items(problems)
        } else {
            Vec::new()
        }
    };
    let mut names: BTreeSet<String> = BTreeSet::new();
    let mut alias_overrides = Vec::new();
    for alias in listed("alias_overrides", problems) {
        let name_at = alias.at("match");
        if !names.insert(name_at.name(problems)) {
            name_at.problem(problems, "another alias already matches this name");
        }
        exercise(&alias.at("canonical"), problems);
        for optional in ["historical_canonical", "forward_alias"] {
            let at = alias.at(optional);
            if at.exists() {
                exercise(&at, problems);
            }
        }
        let switch = alias.at("switch_date");
        if switch.exists() && Date::parse_prefix(&switch.text(problems)).is_none() {
            switch.problem(problems, "must be a date (YYYY-MM-DD)");
        }
        alias_overrides.extend(alias.table(problems).cloned());
    }
    let mut classification_patterns = Vec::new();
    for rule in listed("classification_patterns", problems) {
        rule.at("pattern").name(problems);
        let canonical = rule.at("canonical");
        if canonical.exists() {
            exercise(&canonical, problems);
        } else {
            rule.at("synthetic").table(problems);
        }
        classification_patterns.extend(rule.table(problems).cloned());
    }
    NameRules {
        alias_overrides,
        classification_patterns,
    }
}

//! The injury-region policy: which lifts load a region and how a flare is read.

use super::node::Node;
use super::problem::Problems;
use super::profile::{setting, PROFILE};
use super::taxonomy::Vocabulary;
use serde::Serialize;
use serde_json::{Map, Value};

/// The exercises a region's loading is read from. The four lists are alternatives.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Link {
    pub patterns: Vec<String>,
    pub muscles: Vec<String>,
    pub flags: Vec<String>,
    pub exercises: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
#[allow(clippy::struct_excessive_bools)] // Four independent switches from the document.
pub struct InjuryRegion {
    pub region: String,
    pub label: String,
    pub direct: Link,
    pub indirect: Link,
    pub irritants: Link,
    pub base_symptom_free_days: i64,
    pub days_per_prior_flare: i64,
    pub max_symptom_free_days: i64,
    pub base_min_tolerated_sessions: i64,
    pub sessions_per_prior_flare: i64,
    pub max_min_tolerated_sessions: i64,
    pub max_entry_age_days: i64,
    pub verify_within_days: i64,
    pub min_session_load: i64,
    pub signal_enabled: bool,
    pub deload_enabled: bool,
    pub attribution_scope_enabled: bool,
    pub load_weight_direct: i64,
    pub load_weight_indirect: i64,
    pub back_flare_enabled: bool,
}

/// The one injury policy every reader uses, saved changes included.
#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct InjuryPolicy {
    /// In document order.
    pub regions: Vec<InjuryRegion>,
    pub ceiling_direct: f64,
    pub ceiling_indirect: f64,
    pub flare_mild_max_level: i64,
    pub flare_full_min_level: i64,
    pub load_weight_direct: i64,
    pub load_weight_indirect: i64,
}

pub(crate) fn read(
    document: &Node,
    values: &Map<String, Value>,
    known: &Vocabulary,
    problems: &mut Problems,
) -> InjuryPolicy {
    let weight = |name: &str, problems: &mut Problems| {
        document
            .at("load_weights")
            .at(name)
            .integer_from(problems, 1)
    };
    let weights = (weight("direct", problems), weight("indirect", problems));
    if document.at("load_ceiling").at("excluded_regions").exists() {
        document.at("load_ceiling").at("excluded_regions").problem(
            problems,
            "is no longer supported; the generic ceiling skips the back-flare region",
        );
    }
    let defaults = document.at("defaults");
    let back_flare = setting(values, "injuries.policy.back_flare_region").text(problems);
    let regions: Vec<InjuryRegion> = document
        .at("regions")
        .entries(problems)
        .iter()
        .map(|(name, body)| {
            region(name, body, &defaults, weights, known, problems).with_settings(
                values,
                &back_flare,
                problems,
            )
        })
        .collect();
    if regions.is_empty() && document.at("regions").exists() {
        document.at("regions").problem(
            problems,
            "no regions configured; the signal would say nothing",
        );
    }
    let marked = |region: &&InjuryRegion| {
        let policy = document.at("regions").at(&region.region).at("policy");
        policy.at("back_flare").value() == Some(&Value::Bool(true))
    };
    if regions.iter().filter(marked).count() != 1 {
        document
            .at("regions")
            .problem(problems, "exactly one region must set policy.back_flare");
    }
    for key in values.keys() {
        let named = key
            .strip_prefix("injuries.regions.")
            .and_then(|key| key.strip_suffix(".attribution_scope"));
        if let Some(named) = named {
            if !regions.iter().any(|region| region.region == named) {
                problems.push(
                    PROFILE,
                    key,
                    format!("{key} names unconfigured region '{named}'"),
                );
            }
        }
    }
    let (flare_mild_max_level, flare_full_min_level) = flare_levels(values, problems);
    InjuryPolicy {
        regions,
        ceiling_direct: setting(values, "injuries.load_ceiling.direct").number(problems),
        ceiling_indirect: setting(values, "injuries.load_ceiling.indirect").number(problems),
        flare_mild_max_level,
        flare_full_min_level,
        load_weight_direct: weights.0,
        load_weight_indirect: weights.1,
    }
}

/// The mild/full boundary must split the 0-3 symptom scale with no gap, or a recorded level would
/// have no severity, or two.
fn flare_levels(values: &Map<String, Value>, problems: &mut Problems) -> (i64, i64) {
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
    (mild, full)
}

fn region(
    name: &str,
    body: &Node,
    defaults: &Node,
    weights: (i64, i64),
    known: &Vocabulary,
    problems: &mut Problems,
) -> InjuryRegion {
    if name.is_empty() || name != name.trim().to_lowercase() {
        body.problem(
            problems,
            "a region name must be lower case, without outer spaces",
        );
    }
    let mut days = |field: &str, minimum: i64| {
        let own = body.at(field);
        let node = if own.exists() {
            own
        } else {
            defaults.at(field)
        };
        node.integer_from(problems, minimum)
    };
    let base_symptom_free_days = days("base_symptom_free_days", 1);
    let days_per_prior_flare = days("days_per_prior_flare", 0);
    let max_symptom_free_days = days("max_symptom_free_days", 1);
    let base_min_tolerated_sessions = days("base_min_tolerated_sessions", 1);
    let sessions_per_prior_flare = days("sessions_per_prior_flare", 0);
    let max_min_tolerated_sessions = days("max_min_tolerated_sessions", 1);
    let max_entry_age_days = days("max_entry_age_days", 1);
    let verify_within_days = days("verify_within_days", 1);
    let min_session_load = days("min_session_load", 1);
    if max_symptom_free_days < base_symptom_free_days {
        body.problem(
            problems,
            "max_symptom_free_days is below base_symptom_free_days",
        );
    }
    if max_min_tolerated_sessions < base_min_tolerated_sessions {
        body.problem(
            problems,
            "max_min_tolerated_sessions is below base_min_tolerated_sessions",
        );
    }
    let links = body.at("links");
    let policy = body.at("policy");
    InjuryRegion {
        region: name.to_string(),
        label: body.at("label").text(problems),
        direct: link(&links.at("direct"), known, problems),
        indirect: link(&links.at("indirect"), known, problems),
        irritants: link(&links.at("irritants"), known, problems),
        base_symptom_free_days,
        days_per_prior_flare,
        max_symptom_free_days,
        base_min_tolerated_sessions,
        sessions_per_prior_flare,
        max_min_tolerated_sessions,
        max_entry_age_days,
        verify_within_days,
        min_session_load,
        signal_enabled: policy.at("signal").boolean(problems),
        deload_enabled: policy.at("deload").boolean(problems),
        attribution_scope_enabled: policy.at("attribution_scope").boolean(problems),
        load_weight_direct: weights.0,
        load_weight_indirect: weights.1,
        back_flare_enabled: false,
    }
}

impl InjuryRegion {
    fn with_settings(
        mut self,
        values: &Map<String, Value>,
        back_flare: &str,
        problems: &mut Problems,
    ) -> Self {
        self.back_flare_enabled = self.region == back_flare;
        let scope = format!("injuries.regions.{}.attribution_scope", self.region);
        self.attribution_scope_enabled = setting(values, &scope).boolean(problems);
        self
    }
}

/// A list that is not written is empty. A name the taxonomy does not know is a typo that would
/// make the region load nothing, which reads as "no exposure".
fn link(at: &Node, known: &Vocabulary, problems: &mut Problems) -> Link {
    let mut names = |field: &str, known: &std::collections::BTreeSet<String>| {
        let node = at.at(field);
        if !node.exists() {
            return Vec::new();
        }
        let listed = node.texts(problems);
        let unknown: Vec<&str> = listed
            .iter()
            .map(String::as_str)
            .filter(|name| !known.contains(*name))
            .collect();
        if !unknown.is_empty() {
            node.problem(problems, format!("unknown {field}: {}", unknown.join(", ")));
        }
        listed
    };
    Link {
        patterns: names("patterns", &known.patterns),
        muscles: names("muscles", &known.muscles),
        flags: names("flags", &known.flags),
        exercises: names("exercises", &known.exercises),
    }
}

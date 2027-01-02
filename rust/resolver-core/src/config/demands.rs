//! What an exercise demands, per dimension, and the evidence for saying so.
//!
//! The athlete's own ratings live in a second document that wins per exercise and dimension.
//! An exercise nobody rated is `unknown`, never low.

use super::documents::Documents;
use super::exercises::known;
use super::node::Node;
use super::problem::Problems;
use crate::dates::Date;
use crate::input::DemandLevel;
use serde::Serialize;
use std::collections::{BTreeMap, BTreeSet};

const DIMENSIONS: [&str; 6] = [
    "axial_spinal",
    "trunk_stability",
    "technical",
    "local_muscular",
    "systemic",
    "eccentric_damage",
];
const CONFIDENCES: [&str; 3] = ["supported", "provisional", "contested"];
const STUDY_TYPES: [&str; 5] = [
    "systematic_review",
    "controlled",
    "biomechanical",
    "expert",
    "other",
];

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Demands {
    pub reviewed_on: String,
    pub evidence: BTreeMap<String, Evidence>,
    /// Exercise -> dimension -> claim.
    pub claims: BTreeMap<String, BTreeMap<String, Claim>>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Evidence {
    pub citation: String,
    pub doi: Option<String>,
    pub url: Option<String>,
    pub study_type: String,
    pub population: Option<String>,
    pub outcome: Option<String>,
    pub applicability: Option<String>,
    pub confidence: String,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct Claim {
    pub level: DemandLevel,
    pub confidence: Option<String>,
    pub reason: Option<String>,
    pub evidence: Vec<String>,
}

impl Demands {
    pub(crate) fn levels(&self, exercise: &str) -> BTreeMap<String, DemandLevel> {
        let claims = self.claims.get(exercise);
        DIMENSIONS
            .iter()
            .map(|dimension| {
                let claim = claims.and_then(|claims| claims.get(*dimension));
                let level = claim.map_or(DemandLevel::Unknown, |claim| claim.level);
                ((*dimension).to_string(), level)
            })
            .collect()
    }
}

pub(crate) fn read(
    documents: Documents,
    ids: &BTreeSet<String>,
    problems: &mut Problems,
) -> Demands {
    let (shipped, local) = ("exercise_demands", "exercise_demands_local");
    let mut sources = vec![Node::new(
        shipped,
        "",
        documents.required(shipped, problems),
    )];
    let own = Node::new(local, "", documents.0.get(local));
    if own
        .value()
        .is_some_and(|value| *value != serde_json::json!({}))
    {
        sources.push(own);
    }

    let mut reviewed_on = String::new();
    let mut evidence = BTreeMap::new();
    for source in &sources {
        source.schema(problems, "1.0.0");
        source.only(
            problems,
            &["schema_version", "reviewed_on", "evidence", "exercises"],
        );
        let reviewed_at = source.at("reviewed_on");
        reviewed_on = reviewed_at.text(problems);
        if reviewed_at.exists() && Date::parse_prefix(&reviewed_on).is_none() {
            reviewed_at.problem(problems, "must be a date (YYYY-MM-DD)");
        }
        let listed = source.at("evidence");
        if listed.exists() {
            for (id, at) in listed.entries(problems) {
                evidence.insert(id, study(&at, problems));
            }
        }
    }

    // The last source wins, so an overruled claim is not checked.
    let mut stated: BTreeMap<String, BTreeMap<String, Node>> = BTreeMap::new();
    for source in &sources {
        let exercises = source.at("exercises");
        if !exercises.exists() {
            continue;
        }
        for (id, at) in exercises.entries(problems) {
            known(&at, &id, ids, problems);
            let dimensions = stated.entry(id).or_default();
            for (dimension, claim) in at.entries(problems) {
                dimensions.insert(dimension, claim);
            }
        }
    }
    let mut claims = BTreeMap::new();
    for (id, dimensions) in stated {
        let mut rated = BTreeMap::new();
        for (dimension, at) in dimensions {
            if !DIMENSIONS.contains(&dimension.as_str()) {
                at.problem(
                    problems,
                    format!("is not a demand; use one of {}", DIMENSIONS.join(", ")),
                );
            }
            rated.insert(dimension, claim(&at, &evidence, problems));
        }
        claims.insert(id, rated);
    }
    Demands {
        reviewed_on,
        evidence,
        claims,
    }
}

fn study(at: &Node, problems: &mut Problems) -> Evidence {
    let mut optional = |name: &str| at.at(name).optional_name(problems);
    let (doi, url) = (optional("doi"), optional("url"));
    let (population, outcome) = (optional("population"), optional("outcome"));
    let applicability = optional("applicability");
    if doi.is_none() && url.is_none() {
        at.problem(problems, "a doi or url is required");
    }
    let confidence = at.at("confidence");
    Evidence {
        citation: at.at("citation").name(problems),
        study_type: at.at("study_type").one_of(problems, &STUDY_TYPES),
        confidence: if confidence.exists() {
            confidence.one_of(problems, &CONFIDENCES)
        } else {
            "provisional".to_string()
        },
        doi,
        url,
        population,
        outcome,
        applicability,
    }
}

fn claim(at: &Node, evidence: &BTreeMap<String, Evidence>, problems: &mut Problems) -> Claim {
    let level = match at
        .at("level")
        .one_of(problems, &["unknown", "low", "moderate", "high"])
        .as_str()
    {
        "low" => DemandLevel::Low,
        "moderate" => DemandLevel::Moderate,
        "high" => DemandLevel::High,
        _ => DemandLevel::Unknown,
    };
    let evidence_at = at.at("evidence");
    let cited = if evidence_at.exists() {
        evidence_at.texts(problems)
    } else {
        Vec::new()
    };
    for id in cited.iter().filter(|id| !evidence.contains_key(*id)) {
        evidence_at.problem(problems, format!("'{id}' is not listed evidence"));
    }
    let confidence_at = at.at("confidence");
    if level == DemandLevel::Unknown {
        return Claim {
            level,
            confidence: confidence_at.optional_name(problems),
            reason: None,
            evidence: cited,
        };
    }
    let confidence = confidence_at.one_of(problems, &CONFIDENCES);
    if cited.is_empty() && ["supported", "contested"].contains(&confidence.as_str()) {
        evidence_at.problem(
            problems,
            format!("a {confidence} claim needs at least one piece of evidence"),
        );
    }
    Claim {
        level,
        confidence: Some(confidence),
        reason: Some(at.at("reason").name(problems)),
        evidence: cited,
    }
}

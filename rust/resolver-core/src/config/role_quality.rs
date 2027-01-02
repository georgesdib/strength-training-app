//! How finalists are compared per role. Every class value comes from the document.

use super::node::Node;
use super::problem::Problems;
use crate::input::{
    ClassScale, ExposureSettings, RoleQualityCriteria, RoleQualitySettings, SuitabilityClasses,
    TaxMandatoryAxes,
};
use serde::Serialize;
use std::collections::BTreeMap;

const ROLES: [&str; 3] = ["main", "secondary", "accessory"];
const TAX_AXES: [&str; 4] = ["axial", "systemic", "skill", "rom"];

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct RoleQuality {
    /// What the comparison in the core uses.
    pub settings: RoleQualitySettings,
    /// Ranks a selection tax. Only the flag-off resolver uses it (#156).
    pub tax: ClassScale,
    /// Demand class -> rating from 1 to 3, already applied to the exercise table.
    pub stimulus_rubric: BTreeMap<String, i32>,
}

fn class(at: &Node, problems: &mut Problems) -> i32 {
    at.count(problems, 0)
}

pub(crate) fn read(document: &Node, problems: &mut Problems) -> RoleQuality {
    let scale = |name: &str, tolerant: bool, problems: &mut Problems| {
        let at = document.at(name);
        let tolerance = at.at("tolerance");
        if tolerance.exists() && !tolerant {
            tolerance.problem(
                problems,
                "has no effect here; only the volume scales have one",
            );
        }
        ClassScale {
            classes: at
                .at("classes")
                .entries(problems)
                .iter()
                .map(|(name, at)| (name.clone(), class(at, problems)))
                .collect(),
            missing: class(&at.at("missing"), problems),
            tolerance: tolerant.then(|| tolerance.number(problems)),
        }
    };
    let priority_at = document.at("role_priority");
    let role_priority = priority_at.distinct_names(problems);
    for role in role_priority
        .iter()
        .filter(|role| !ROLES.contains(&role.as_str()))
    {
        priority_at.problem(
            problems,
            format!("'{role}' is not one of {}", ROLES.join(", ")),
        );
    }
    let suitability_at = document.at("suitability");
    let mut stimulus_rubric = BTreeMap::new();
    for (name, at) in document.at("stimulus").at("rubric").entries(problems) {
        // An empty entry says that the class has no rating.
        if at.exists() {
            let rating = at.count(problems, 1);
            if rating > 3 {
                at.problem(problems, "must be 1, 2 or 3");
            }
            stimulus_rubric.insert(name, rating);
        }
    }
    RoleQuality {
        settings: RoleQualitySettings {
            role_priority,
            criteria: criteria(&document.at("criteria"), problems),
            specificity: scale("specificity", false, problems),
            exposure: exposure(&document.at("exposure"), problems),
            suitability: SuitabilityClasses {
                explicit_positive: class(&suitability_at.at("explicit_positive"), problems),
                unrated: class(&suitability_at.at("unrated"), problems),
                eligible_with_caution: class(&suitability_at.at("eligible_with_caution"), problems),
            },
            complementarity: scale("complementarity", false, problems),
            volume_usefulness: scale("volume_usefulness", true, problems),
            redundancy: scale("redundancy", false, problems),
            coverage: scale("coverage", false, problems),
            productive_volume: scale("productive_volume", true, problems),
            stimulus_to_fatigue: scale("stimulus_to_fatigue", false, problems),
            tax_mandatory_axes: mandatory_axes(&document.at("tax").at("mandatory_axes"), problems),
        },
        tax: scale("tax", false, problems),
        stimulus_rubric,
    }
}

fn criteria(at: &Node, problems: &mut Problems) -> RoleQualityCriteria {
    let mut order = |role: &str| {
        let at = at.at(role);
        let listed = at.distinct_names(problems);
        if at.exists() && listed.is_empty() {
            at.problem(problems, "must list at least one criterion");
        }
        listed
    };
    RoleQualityCriteria {
        main: order("main"),
        secondary: order("secondary"),
        accessory: order("accessory"),
    }
}

fn exposure(at: &Node, problems: &mut Problems) -> ExposureSettings {
    let (age_at, classes_at) = (at.at("e1rm_age_days"), at.at("classes"));
    ExposureSettings {
        heavy_band: at.at("heavy_band").number(problems),
        e1rm_full_days: age_at.at("full").integer(problems),
        e1rm_partial_days: age_at.at("partial").integer(problems),
        full: class(&classes_at.at("full"), problems),
        partial: class(&classes_at.at("partial"), problems),
        below_band: class(&classes_at.at("below_band"), problems),
        missing: class(&classes_at.at("missing"), problems),
    }
}

fn mandatory_axes(at: &Node, problems: &mut Problems) -> TaxMandatoryAxes {
    let mut axes = |kind: &str| {
        let at = at.at(kind);
        let axes = at.distinct_names(problems);
        for axis in axes
            .iter()
            .filter(|axis| !TAX_AXES.contains(&axis.as_str()))
        {
            at.problem(
                problems,
                format!("'{axis}' is not one of {}", TAX_AXES.join(", ")),
            );
        }
        axes
    };
    TaxMandatoryAxes {
        essential: axes("essential"),
        accessory: axes("accessory"),
    }
}

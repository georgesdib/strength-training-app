//! What each session contains: its slots, and the exercises each slot chooses from.

use super::collections::Collection;
use super::documents::Documents;
use super::exercises::{known, Exercise, SESSION_ROLES};
use super::node::Node;
use super::patterns::Patterns;
use super::problem::Problems;
use crate::input::{ChooseOneGroup, FlareOverride, LoadSource, Role, Scheme};
use crate::schedule::{ScheduleFamily, ScheduleRotation};
use serde::Serialize;
use std::collections::{BTreeMap, BTreeSet};

/// The sessions of the rotation, in the order every list of them uses.
pub(crate) const SESSION_TYPES: [&str; 4] = ["squat", "hinge", "bench_squat", "bench_hinge"];
/// The session built from the optional slots of the others.
const ACCESSORY: &str = "accessory";

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Sessions {
    pub rotation: ScheduleRotation,
    /// The four of the rotation, then the accessory-only session.
    pub templates: Vec<SessionTemplate>,
    pub limits: SessionLimits,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct SessionTemplate {
    pub session_type: String,
    pub label: String,
    /// The emphasis it counts towards. The accessory-only session has none.
    pub family: Option<String>,
    /// For a family with several sessions: the session this one supports.
    pub supports: Option<String>,
    /// A hinge day refuses direct erector work (PRG-SCHED-001).
    pub hinge_day: bool,
    pub slots: Vec<TemplateSlot>,
    /// Neighbouring slots of which exactly one is used.
    pub choose_one: Vec<ChooseOneGroup>,
    pub required_patterns: Vec<RequiredPattern>,
    pub main_slot_id: Option<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct TemplateSlot {
    pub id: String,
    pub role: Role,
    pub collection: String,
    pub essential: bool,
    pub scheme: Scheme,
    /// A stated back-flare treatment; absent means the exercise decides.
    pub flare_override: Option<FlareOverride>,
    /// Shown before an exercise is chosen, and used by the fixed plan. It gives no advantage.
    pub default_exercise: String,
    /// The default exercise's pattern.
    pub pattern: String,
    /// Exercise ids, in the collection's order.
    pub candidates: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RequiredPattern {
    pub pattern: String,
    pub volume_target_key: String,
    /// A pattern that is switched off is not required.
    pub enabled: bool,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct SessionLimits {
    pub max_per_pattern: u32,
    pub max_per_primary_muscle: u32,
    /// Lifts that never get a top set, and why.
    pub top_set_exceptions: BTreeMap<String, String>,
}

/// What the templates refer to.
pub(crate) struct Known<'a> {
    pub(crate) exercises: &'a [Exercise],
    pub(crate) ids: &'a BTreeSet<String>,
    pub(crate) patterns: &'a Patterns,
    pub(crate) collections: &'a [Collection],
}

impl Known<'_> {
    fn pattern_of(&self, exercise: &str) -> Option<&str> {
        let found = self.exercises.iter().find(|entry| entry.id == exercise)?;
        found.pattern.as_deref()
    }
}

pub(crate) fn read(documents: Documents, known: &Known, problems: &mut Problems) -> Sessions {
    let (types, policy) = ("session_types", "template_resolver");
    let document = Node::new(types, "", documents.required(types, problems));
    let policy = Node::new(policy, "", documents.required(policy, problems));
    document.schema(problems, "2.2.0");
    policy.schema(problems, "2.0.0");
    policy.only(
        problems,
        &[
            "schema_version",
            "required_patterns",
            "redundancy",
            "top_set",
        ],
    );
    let sessions_at = document.at(types);
    sessions_at.only(problems, &SESSION_TYPES);
    let required_at = policy.at("required_patterns");
    required_at.only(problems, &SESSION_TYPES);

    let rotation = rotation(&document.at("rotation"), problems);
    let mut templates: Vec<SessionTemplate> = SESSION_TYPES
        .iter()
        .map(|name| {
            let mut session = session(name, &sessions_at.at(name), known, problems);
            session.required_patterns =
                required(&required_at.at(name), &session.slots, known, problems);
            session
        })
        .collect();
    families(&rotation, &templates, &document, problems);
    templates.push(accessory(&templates, known));
    Sessions {
        rotation,
        templates,
        limits: limits(&policy, known.ids, problems),
    }
}

fn rotation(at: &Node, problems: &mut Problems) -> ScheduleRotation {
    let families_at = at.at("families");
    let mut families: Vec<ScheduleFamily> = Vec::new();
    for row in families_at.items(problems) {
        let family = row.at("family").name(problems);
        if families.iter().any(|known| known.family == family) {
            row.problem(problems, format!("'{family}' is listed twice"));
        }
        families.push(ScheduleFamily {
            family,
            target: row.at("target").count(problems, 1),
        });
    }
    if families_at.exists() && families.is_empty() {
        families_at.problem(problems, "must list at least one family");
    }
    ScheduleRotation {
        window_sessions: at.at("window_sessions").count(problems, 1),
        families,
    }
}

/// Every session belongs to a family of the rotation, and every family has a session.
fn families(
    rotation: &ScheduleRotation,
    templates: &[SessionTemplate],
    document: &Node,
    problems: &mut Problems,
) {
    let sessions_at = document.at("session_types");
    let listed = |name: &str| rotation.families.iter().any(|known| known.family == name);
    for session in templates {
        let at = sessions_at.at(&session.session_type);
        let family = session.family.as_deref().unwrap_or_default();
        if !family.is_empty() && !listed(family) {
            at.at("family")
                .problem(problems, format!("'{family}' is not in rotation.families"));
        }
        let shared = templates
            .iter()
            .filter(|other| other.family == session.family)
            .count();
        match &session.supports {
            Some(other) if !SESSION_TYPES.contains(&other.as_str()) => at
                .at("supports")
                .problem(problems, format!("'{other}' is not a session type")),
            None if shared > 1 && !family.is_empty() => at.at("supports").problem(
                problems,
                format!("is required, because family '{family}' has several sessions"),
            ),
            _ => {}
        }
    }
    for family in &rotation.families {
        let used = |session: &SessionTemplate| session.family.as_deref() == Some(&family.family);
        if !templates.iter().any(used) {
            document
                .at("rotation")
                .at("families")
                .problem(problems, format!("'{}' has no session type", family.family));
        }
    }
}

fn session(name: &str, at: &Node, known: &Known, problems: &mut Problems) -> SessionTemplate {
    let prescription = at.at("prescription");
    let slots_at = prescription.at("slots");
    let mut slots: Vec<TemplateSlot> = Vec::new();
    for entry in slots_at.items(problems) {
        let id_at = entry.at("id");
        let id = id_at.name(problems);
        if slots.iter().any(|slot| slot.id == id) {
            id_at.problem(
                problems,
                format!("'{id}' is already the id of another slot"),
            );
        }
        let entry = entry.called(&id);
        slots.push(slot(id, &entry, known, problems));
    }
    let main: Vec<&str> = slots
        .iter()
        .filter(|slot| slot.role == Role::Main)
        .map(|slot| slot.id.as_str())
        .collect();
    if slots_at.exists() && main.len() != 1 {
        slots_at.problem(
            problems,
            format!(
                "exactly one slot must have the role 'primary'; found {}",
                main.len()
            ),
        );
    }
    let main_slot_id = main.first().map(ToString::to_string);
    SessionTemplate {
        session_type: name.to_string(),
        label: at
            .at("label")
            .optional_name(problems)
            .unwrap_or_else(|| name.to_string()),
        family: Some(at.at("family").name(problems)),
        supports: at.at("supports").optional_name(problems),
        hinge_day: at.at("hinge_day").boolean(problems),
        choose_one: choices(&prescription.at("choose_one"), &slots, problems),
        slots,
        required_patterns: Vec::new(),
        main_slot_id,
    }
}

fn slot(id: String, at: &Node, known: &Known, problems: &mut Problems) -> TemplateSlot {
    for retired in ["exercise", "exercise_variants"] {
        if at.at(retired).exists() {
            at.at(retired).problem(
                problems,
                "is retired; use collection, default_exercise and role",
            );
        }
    }
    let role_at = at.at("role");
    let stated_role = role_at.one_of(problems, &SESSION_ROLES);
    let role = match stated_role.as_str() {
        "primary" => Role::Main,
        "support" => Role::Secondary,
        "power" => Role::Power,
        _ => Role::Accessory,
    };
    let essential_at = at.at("essential");
    let essential = essential_at.boolean(problems);
    if essential_at.exists() && !essential && matches!(role, Role::Main | Role::Secondary) {
        essential_at.problem(problems, format!("must be true for a {stated_role} slot"));
    }
    let scheme = scheme(at, problems);
    if scheme.power != (role == Role::Power) {
        at.at("power")
            .problem(problems, "role 'power' and power: true go together");
    }

    let collection_at = at.at("collection");
    let collection = collection_at.name(problems);
    let found = known
        .collections
        .iter()
        .find(|entry| entry.name == collection);
    if found.is_none() && !collection.is_empty() {
        collection_at.problem(problems, format!("'{collection}' is not a collection"));
    }
    let members = found.map_or_else(Vec::new, |entry| entry.members.clone());
    if let Some(found) = found.filter(|entry| entry.role != stated_role) {
        role_at.problem(
            problems,
            format!(
                "must be '{}', the role of collection '{collection}'",
                found.role
            ),
        );
    }
    let default_at = at.at("default_exercise");
    let default_exercise = match default_at.optional_name(problems) {
        Some(exercise) => {
            if found.is_some() && !members.contains(&exercise) {
                default_at.problem(
                    problems,
                    format!("'{exercise}' is not in collection '{collection}'"),
                );
            }
            exercise
        }
        None => members.first().cloned().unwrap_or_default(),
    };
    let flare_at = at.at("flare");
    let flare_override = if flare_at.exists() {
        match flare_at
            .one_of(problems, &["auto", "hold_effort", "erector_dose"])
            .as_str()
        {
            "hold_effort" => Some(FlareOverride::HoldEffort),
            "erector_dose" => Some(FlareOverride::ErectorDose),
            _ => None,
        }
    } else {
        None
    };
    TemplateSlot {
        id,
        role,
        essential,
        scheme,
        flare_override,
        pattern: known
            .pattern_of(&default_exercise)
            .unwrap_or_default()
            .to_string(),
        default_exercise,
        candidates: members,
        collection,
    }
}

fn scheme(at: &Node, problems: &mut Problems) -> Scheme {
    let power = at.at("power").flag(problems);
    let (rir_at, stop_at) = (at.at("rir"), at.at("quality_stop"));
    let (mut rir, mut quality_stop) = (None, None);
    if power {
        if rir_at.exists() {
            rir_at.problem(
                problems,
                "power work has no RIR target; use quality_stop (DEC-POWER-02)",
            );
        }
        quality_stop = Some(stop_at.name(problems));
    } else {
        if stop_at.exists() {
            stop_at.problem(problems, "is only for power work");
        }
        let (low, high) = (
            rir_at.at("low").working_rir(problems),
            rir_at.at("high").working_rir(problems),
        );
        if low > high {
            rir_at.problem(problems, "low must not exceed high");
        }
        rir = Some((low, high));
    }
    let reps_at = at.at("reps");
    let (reps_low, reps_high): (u32, u32) = (
        reps_at.at("low").count(problems, 1),
        reps_at.at("high").count(problems, 1),
    );
    if reps_low > reps_high {
        reps_at.problem(problems, "low must not exceed high");
    }
    let rest_at = at.at("rest_s");
    let load_source = match at
        .at("load_source")
        .one_of(problems, &["e1rm", "double_progression", "bodyweight"])
        .as_str()
    {
        "double_progression" => LoadSource::DoubleProgression,
        "bodyweight" => LoadSource::Bodyweight,
        _ => LoadSource::E1rm,
    };
    Scheme {
        sets: at.at("sets").count(problems, 1),
        reps_low,
        reps_high,
        rir_low: rir.map(|(low, _)| low),
        rir_high: rir.map(|(_, high)| high),
        rest_seconds: rest_at.exists().then(|| rest_at.count(problems, 0)),
        load_source,
        power,
        quality_stop,
    }
}

fn choices(at: &Node, slots: &[TemplateSlot], problems: &mut Problems) -> Vec<ChooseOneGroup> {
    if !at.exists() {
        return Vec::new();
    }
    let mut groups: Vec<ChooseOneGroup> = Vec::new();
    for (id, group) in at.entries(problems) {
        let slot_ids = group.distinct_names(problems);
        if group.exists() && slot_ids.len() < 2 {
            group.problem(problems, "needs at least two slots to choose from");
        }
        let mut positions = Vec::new();
        for slot_id in &slot_ids {
            match slots.iter().position(|slot| &slot.id == slot_id) {
                Some(position) => positions.push(position),
                None => group.problem(problems, format!("'{slot_id}' is not a slot here")),
            }
            if groups.iter().any(|other| other.slot_ids.contains(slot_id)) {
                group.problem(problems, format!("'{slot_id}' is already in another group"));
            }
        }
        if positions.windows(2).any(|pair| pair[1] != pair[0] + 1) {
            group.problem(problems, "must name neighbouring slots, in their order");
        }
        groups.push(ChooseOneGroup { id, slot_ids });
    }
    groups
}

fn required(
    at: &Node,
    slots: &[TemplateSlot],
    known: &Known,
    problems: &mut Problems,
) -> Vec<RequiredPattern> {
    let names = at.distinct_names(problems);
    if at.exists() && names.is_empty() {
        at.problem(problems, "must list at least one pattern");
    }
    let reachable = |name: &str| {
        slots
            .iter()
            .filter(|slot| slot.role != Role::Power)
            .flat_map(|slot| &slot.candidates)
            .any(|exercise| known.pattern_of(exercise) == Some(name))
    };
    names
        .into_iter()
        .map(|pattern| {
            let listed = known.patterns.find(&pattern);
            if listed.is_none() {
                at.problem(problems, format!("'{pattern}' is not a listed pattern"));
            } else if !reachable(&pattern) {
                at.problem(
                    problems,
                    format!("no slot of this session can train '{pattern}'"),
                );
            }
            RequiredPattern {
                volume_target_key: listed
                    .map_or_else(String::new, |listed| listed.volume_key.clone()),
                enabled: listed.is_some_and(|listed| listed.enabled),
                pattern,
            }
        })
        .collect()
}

fn limits(policy: &Node, ids: &BTreeSet<String>, problems: &mut Problems) -> SessionLimits {
    let redundancy = policy.at("redundancy");
    redundancy.only(problems, &["max_per_pattern", "max_per_primary_muscle"]);
    let top_set = policy.at("top_set");
    top_set.only(problems, &["exceptions"]);
    let mut top_set_exceptions = BTreeMap::new();
    for (exercise, at) in top_set.at("exceptions").entries(problems) {
        known(&at, &exercise, ids, problems);
        top_set_exceptions.insert(exercise, at.name(problems));
    }
    SessionLimits {
        max_per_pattern: redundancy.at("max_per_pattern").count(problems, 1),
        max_per_primary_muscle: redundancy.at("max_per_primary_muscle").count(problems, 1),
        top_set_exceptions,
    }
}

/// The accessory-only session: one slot per collection and pattern of the optional slots, each
/// with its default and at most two exercises of other patterns. Step 6 of issue #172 replaces
/// this narrowing by the full collections.
fn accessory(templates: &[SessionTemplate], known: &Known) -> SessionTemplate {
    let optional = || {
        templates.iter().flat_map(|session| {
            let slots = session.slots.iter().filter(|slot| !slot.essential);
            slots.map(move |slot| (session, slot))
        })
    };
    let default_patterns: BTreeSet<&str> =
        optional().map(|(_, slot)| slot.pattern.as_str()).collect();
    let mut slots: Vec<TemplateSlot> = Vec::new();
    for (session, slot) in optional() {
        let power = slot.scheme.power;
        let taken = slots.iter().any(|other| {
            other.collection == slot.collection
                || (!power && !other.scheme.power && other.pattern == slot.pattern)
        });
        if taken {
            continue;
        }
        let others = slot.candidates.iter().filter(|candidate| {
            let pattern = known.pattern_of(candidate);
            *candidate != &slot.default_exercise
                && pattern != Some(slot.pattern.as_str())
                && !pattern.is_some_and(|pattern| default_patterns.contains(pattern))
        });
        slots.push(TemplateSlot {
            id: format!("acc_{}_{}", session.session_type, slot.id),
            candidates: std::iter::once(&slot.default_exercise)
                .chain(others.take(2))
                .cloned()
                .collect(),
            ..slot.clone()
        });
    }
    SessionTemplate {
        session_type: ACCESSORY.to_string(),
        label: "Accessory only".to_string(),
        family: None,
        supports: None,
        hinge_day: false,
        slots,
        choose_one: Vec::new(),
        required_patterns: Vec::new(),
        main_slot_id: None,
    }
}

//! Every feature policy for the date: the documents with the saved changes applied.

use super::checks;
use super::documents::Documents;
use super::injuries::{self, InjuryPolicy};
use super::load_adjustment::{self, LoadAdjustment};
use super::node::Node;
use super::problem::Problems;
use super::profile::{setting, ResolvedSettings, PROFILE};
use super::settings::SettingDefinition;
use super::taxonomy;
use super::volume::{self, BudgetTargets, VolumePolicy};
use serde::Serialize;
use serde_json::{Map, Value};

const GUARD: &str = "recovery_guard.override";

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct Policies {
    pub undulation: UndulationPolicy,
    pub spinal: SpinalPolicy,
    pub deload: DeloadPolicy,
    pub volume: VolumePolicy,
    pub budget: BudgetTargets,
    pub thresholds: ThresholdPolicy,
    pub injuries: InjuryPolicy,
    pub vbt: VbtPolicy,
    pub decay: DecayPolicy,
    pub continuity: ContinuityCalibrationPolicy,
    pub fatigue: FatigueModelPolicy,
    pub warmup: WarmupPolicy,
    pub guard: GuardPolicy,
    pub minimum_session: MinimumSessionPolicy,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct UndulationPolicy {
    pub enabled: bool,
    pub cycle_weeks: i64,
    /// Cycle week -> layer -> scheme name.
    pub weeks: Map<String, Value>,
    pub fallback_main: String,
    pub fallback_accessory: String,
    pub maximal_hinge_allowed: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Serialize)]
pub struct Band {
    pub max: f64,
    pub factor: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct SpinalPolicy {
    pub cap: f64,
    pub costs: Map<String, Value>,
    pub set_factors: Vec<Band>,
    pub intensity_factors: Vec<Band>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
#[allow(clippy::struct_excessive_bools)] // Independent settings.
pub struct DeloadPolicy {
    pub enabled: bool,
    pub scheduled_enabled: bool,
    pub every_weeks: i64,
    pub reactive_enabled: bool,
    pub reactive_weeks: i64,
    pub reactive_flares: i64,
    pub local_enabled: bool,
    pub local_lookback_days: i64,
    pub local_scope: String,
    pub local_scope_confidences: Vec<String>,
    pub set_reduction: i64,
    pub minimum_sets: i64,
    pub include_essential: bool,
    pub load_multiplier: f64,
    pub rir_add: i64,
    pub primary_rir_cap: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ThresholdPolicy {
    pub increment_kg: f64,
    pub per_exercise_increment_kg: Map<String, Value>,
    pub rounding: String,
    pub e1rm_window_days: i64,
    pub e1rm_source: String,
    pub e1rm_robust_window_days: i64,
    pub e1rm_max_reliable_reps: i64,
    pub e1rm_max_usable_reps: i64,
    pub plausibility_enabled: bool,
    pub plausibility_reference_days: i64,
    pub plausibility_min_sets: i64,
    pub plausibility_max_above_reference: f64,
    pub fatigue_load_multiplier: f64,
    pub back_flare_erector_sets: i64,
    pub back_flare_erector_added_kg: f64,
    pub back_flare_main_rir: i64,
    pub back_flare_mild_main_rir: i64,
    pub core_min_factor: f64,
    pub core_max_factor: f64,
    pub automatic_load_stack_floor: f64,
    pub continuity_short_days: i64,
    pub continuity_medium_days: i64,
    pub continuity_long_days: i64,
    pub continuity_medium_multiplier: f64,
    pub continuity_long_multiplier: f64,
    pub continuity_rir_bump: i64,
    pub continuity_anchor_max_excess: f64,
    pub load_adjustment: LoadAdjustment,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct VbtPolicy {
    pub window_days: i64,
    pub min_sets_lift: i64,
    pub min_sessions_lift: i64,
    pub min_sets_family: i64,
    pub min_distinct_loads: i64,
    pub min_load_span: f64,
    pub min_load_fraction: f64,
    pub load_extrapolation_fraction: f64,
    pub load_median_fallback_fraction: f64,
    pub max_extrapolated_band_mps: f64,
    pub interpolated_rir_high: i64,
    pub reps_min: i64,
    pub reps_max: i64,
    pub fit_rir_low: i64,
    pub fit_rir_high: i64,
    pub outlier_k: f64,
    pub outlier_min_group: i64,
    pub outlier_passes: i64,
    pub pooled_min_sets_per_rep: i64,
    pub min_distinct_reps: i64,
    pub target_rir_low: i64,
    pub target_rir_high: i64,
    pub unreliable_exercises: Vec<String>,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct DecayPolicy {
    pub apply: bool,
    pub grace_days: f64,
    pub weekly_decay: f64,
    pub max_decay: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct ContinuityCalibrationPolicy {
    pub enabled: bool,
    pub apply: bool,
    pub min_returns_per_band: i64,
    pub min_total_returns: i64,
    pub max_gap_days: i64,
    pub min_ratio: f64,
    pub max_ratio: f64,
    pub bootstrap_samples: i64,
    pub confidence: f64,
    pub max_ci_width: f64,
    pub factor_floor: f64,
    pub allow_relax_fixed: bool,
    pub seed: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct FatigueModelPolicy {
    pub enabled: bool,
    pub fitness_half_life_days: f64,
    pub fatigue_half_life_days: f64,
    pub min_observations: i64,
    pub min_span_days: i64,
    pub min_r2: f64,
    pub max_condition: f64,
    pub pooling_k: f64,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct WarmupPolicy {
    pub enabled: bool,
    pub percents: Vec<f64>,
    pub reps: Vec<i64>,
    pub apply_to_essential: bool,
    pub bar_kg: f64,
    pub bar_reps: i64,
}

#[derive(Debug, Clone, PartialEq, Serialize)]
pub struct GuardPolicy {
    pub lookback_days: i64,
    pub active_back_symptom_days: i64,
    pub windows: Map<String, Value>,
    pub patterns: GuardPatterns,
    pub qualifying: QualifyingSet,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct GuardPatterns {
    pub axial: Vec<String>,
    pub upper: Vec<String>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
pub struct QualifyingSet {
    pub rir: i64,
    pub min_reps: i64,
    pub max_reps: i64,
}

#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct MinimumSessionPolicy {
    pub targets_minutes: Vec<i64>,
    pub default_target_minutes: i64,
    pub accessory_floor_sets: i64,
    pub main_lift_floor_sets: i64,
    pub set_seconds: i64,
    pub warmup_set_seconds: i64,
    pub pattern_history_days: i64,
    pub accessory_max_sets: i64,
}

/// Resolved settings, read by key. Every key was checked, so a wrong type cannot happen.
struct Settings<'a, 'p> {
    values: &'a Map<String, Value>,
    problems: &'p mut Problems,
}

impl<'a> Settings<'a, '_> {
    fn node(&self, key: &str) -> Node<'a> {
        setting(self.values, key)
    }
    fn flag(&mut self, key: &str) -> bool {
        self.node(key).boolean(self.problems)
    }
    fn int(&mut self, key: &str) -> i64 {
        self.node(key).integer(self.problems)
    }
    fn number(&mut self, key: &str) -> f64 {
        self.node(key).number(self.problems)
    }
    fn text(&mut self, key: &str) -> String {
        self.node(key).text(self.problems)
    }
}

pub(crate) fn resolve(
    documents: Documents,
    groups: &[String],
    definitions: &[SettingDefinition],
    resolved: &ResolvedSettings,
    problems: &mut Problems,
) -> Policies {
    fn root<'a>(documents: Documents<'a>, key: &'a str, problems: &mut Problems) -> Node<'a> {
        Node::new(key, "", documents.required(key, problems))
    }
    let (overrides, values) = (&resolved.overrides, &resolved.values);
    let known = taxonomy::vocabulary(&root(documents, "taxonomy", problems), problems);
    let volume_document = volume::document(documents);
    let volume = volume::read(
        &Node::new("volume", "", Some(&volume_document)),
        &Node::new("volume_indirect", "", documents.0.get("volume_indirect")),
        &root(documents, "patterns", problems),
        groups,
        overrides,
        values,
        problems,
    );
    let budget = volume::budget(&volume_document, &volume.ledger_keys, overrides, problems);
    let injuries = injuries::read(
        &root(documents, "injuries", problems),
        values,
        &known,
        problems,
    );
    let undulation = undulation(
        &root(documents, "undulation", problems),
        overrides,
        values,
        problems,
    );
    let thresholds = thresholds(&root(documents, "thresholds", problems), values, problems);
    let warmup = warmup(&root(documents, "warmup", problems), values, problems);
    let guard = guard(
        &root(documents, "recovery_guard", problems),
        overrides,
        &known.exercise_patterns,
        problems,
    );
    let minimum_session = minimum_session(&root(documents, "minimum_session", problems), problems);
    checks::vbt(values, problems);
    let local_scope_confidences = checks::scope_confidences(values, problems);
    let shipped_spinal = definitions
        .iter()
        .find(|definition| definition.key == checks::SPINAL)
        .map(|definition| &definition.default);
    let spinal = spinal(overrides, shipped_spinal, problems);
    let mut read = Settings { values, problems };
    Policies {
        undulation,
        spinal,
        deload: deload(&mut read, local_scope_confidences),
        volume,
        budget,
        thresholds,
        injuries,
        vbt: vbt(&mut read),
        decay: DecayPolicy {
            apply: read.flag("e1rm.decay.apply"),
            grace_days: read.number("e1rm.decay.grace_days"),
            weekly_decay: read.number("e1rm.decay.weekly_decay"),
            max_decay: read.number("e1rm.decay.max_decay"),
        },
        continuity: ContinuityCalibrationPolicy {
            enabled: read.flag("continuity.enabled"),
            apply: read.flag("continuity.apply"),
            min_returns_per_band: read.int("continuity.min_returns_per_band"),
            min_total_returns: read.int("continuity.min_total_returns"),
            max_gap_days: read.int("continuity.max_gap_days"),
            min_ratio: read.number("continuity.min_ratio"),
            max_ratio: read.number("continuity.max_ratio"),
            bootstrap_samples: read.int("continuity.bootstrap_samples"),
            confidence: read.number("continuity.confidence"),
            max_ci_width: read.number("continuity.max_ci_width"),
            factor_floor: read.number("continuity.factor_floor"),
            allow_relax_fixed: read.flag("continuity.allow_relax_fixed"),
            seed: read.int("continuity.seed"),
        },
        fatigue: FatigueModelPolicy {
            enabled: read.flag("fatigue.enabled"),
            fitness_half_life_days: read.number("fatigue.fitness_half_life_days"),
            fatigue_half_life_days: read.number("fatigue.fatigue_half_life_days"),
            min_observations: read.int("fatigue.min_observations"),
            min_span_days: read.int("fatigue.min_span_days"),
            min_r2: read.number("fatigue.min_r2"),
            max_condition: read.number("fatigue.max_condition"),
            pooling_k: read.number("fatigue.pooling_k"),
        },
        warmup,
        guard,
        minimum_session,
    }
}

fn deload(read: &mut Settings, local_scope_confidences: Vec<String>) -> DeloadPolicy {
    DeloadPolicy {
        enabled: read.flag("deload.enabled"),
        scheduled_enabled: read.flag("deload.scheduled.enabled"),
        every_weeks: read.int("deload.scheduled.every_weeks"),
        reactive_enabled: read.flag("deload.reactive.enabled"),
        reactive_weeks: read.int("deload.reactive.consecutive_weeks"),
        reactive_flares: read.int("deload.reactive.consecutive_flares"),
        local_enabled: read.flag("deload.reactive.local.enabled"),
        local_lookback_days: read.int("deload.reactive.local.lookback_days"),
        local_scope: read.text("deload.reactive.local.scope"),
        local_scope_confidences,
        set_reduction: read.int("deload.prescription.set_reduction"),
        minimum_sets: read.int("deload.prescription.minimum_sets_per_item"),
        include_essential: read.flag("deload.prescription.include_essential"),
        load_multiplier: read.number("deload.prescription.load_multiplier"),
        rir_add: read.int("deload.prescription.rir_add"),
        primary_rir_cap: read.int("deload.prescription.primary_rir_cap"),
    }
}

fn vbt(read: &mut Settings) -> VbtPolicy {
    VbtPolicy {
        window_days: read.int("vbt.window_days"),
        min_sets_lift: read.int("vbt.min_sets_lift"),
        min_sessions_lift: read.int("vbt.min_sessions_lift"),
        min_sets_family: read.int("vbt.min_sets_family"),
        min_distinct_loads: read.int("vbt.min_distinct_loads"),
        min_load_span: read.number("vbt.min_load_span"),
        min_load_fraction: read.number("vbt.min_load_fraction"),
        load_extrapolation_fraction: read.number("vbt.load_extrapolation_fraction"),
        load_median_fallback_fraction: read.number("vbt.load_median_fallback_fraction"),
        max_extrapolated_band_mps: read.number("vbt.max_extrapolated_band_mps"),
        interpolated_rir_high: read.int("vbt.interpolated_rir_high"),
        reps_min: read.int("vbt.reps_min"),
        reps_max: read.int("vbt.reps_max"),
        fit_rir_low: read.int("vbt.fit_rir_low"),
        fit_rir_high: read.int("vbt.fit_rir_high"),
        outlier_k: read.number("vbt.outlier_k"),
        outlier_min_group: read.int("vbt.outlier_min_group"),
        outlier_passes: read.int("vbt.outlier_passes"),
        pooled_min_sets_per_rep: read.int("vbt.pooled_min_sets_per_rep"),
        min_distinct_reps: read.int("vbt.min_distinct_reps"),
        target_rir_low: read.int("vbt.target_rir_low"),
        target_rir_high: read.int("vbt.target_rir_high"),
        unreliable_exercises: read.node("vbt.unreliable_exercises").texts(read.problems),
    }
}

/// A saved scheme table applies only together with a saved switch or cycle length, as it always
/// has (see the questions for the owner in the pull request of issue #172).
fn undulation(
    document: &Node,
    overrides: &Map<String, Value>,
    values: &Map<String, Value>,
    problems: &mut Problems,
) -> UndulationPolicy {
    let cycle = document.at("cycle_weeks").integer_from(problems, 1);
    let mut weeks = scheme_weeks(&document.at("weeks"), Some(cycle), problems);
    let changed = ["undulation.enabled", "undulation.cycle_weeks"]
        .iter()
        .any(|key| overrides.contains_key(*key));
    if changed {
        if let Some(saved) = overrides.get("undulation.weeks") {
            weeks = scheme_weeks(
                &Node::new(PROFILE, "undulation.weeks", Some(saved)),
                None,
                problems,
            );
        }
    }
    let mut fallback = |layer: &str| {
        let node = document.at("fallback_schemes").at(layer);
        let name = node.text(problems);
        if node.exists() && name.trim().is_empty() {
            node.problem(problems, "must be a non-empty string");
        }
        name
    };
    let fallback_main = fallback("main");
    let fallback_accessory = fallback("accessory");
    UndulationPolicy {
        enabled: setting(values, "undulation.enabled").boolean(problems),
        cycle_weeks: setting(values, "undulation.cycle_weeks").integer(problems),
        weeks,
        fallback_main,
        fallback_accessory,
        maximal_hinge_allowed: setting(values, "undulation.maximal_hinge_allowed")
            .boolean(problems),
    }
}

fn scheme_weeks(at: &Node, cycle: Option<i64>, problems: &mut Problems) -> Map<String, Value> {
    let mut weeks = Map::new();
    for (name, plan) in at.entries(problems) {
        let week = name.parse::<i64>().ok();
        let inside = cycle.is_none_or(|cycle| week.is_some_and(|week| (1..=cycle).contains(&week)));
        if week.is_none() || !inside {
            plan.problem(
                problems,
                format!(
                    "week {name} is outside a {}-week cycle",
                    cycle.unwrap_or_default()
                ),
            );
        }
        let mut layers = Map::new();
        for (layer, scheme) in plan.entries(problems) {
            // A saved table may hold a layer that nothing reads; it always could.
            if cycle.is_some() && layer != "main" && layer != "accessory" {
                scheme.problem(problems, format!("week {name} has unknown layer '{layer}'"));
            }
            layers.insert(layer, scheme.text(problems).into());
        }
        weeks.insert(name, Value::Object(layers));
    }
    weeks
}

fn spinal(
    overrides: &Map<String, Value>,
    shipped: Option<&Value>,
    problems: &mut Problems,
) -> SpinalPolicy {
    // The default is the whole rule; a saved change states only the parts that differ.
    let base = Node::new("programme_rules", "PRG-SPINE-001.params", shipped);
    let saved = overrides.get(checks::SPINAL);
    let saved = Node::new(PROFILE, checks::SPINAL, saved);
    let pick = |name: &str| {
        let own = saved.at(name);
        if own.exists() {
            own
        } else {
            base.at(name)
        }
    };
    let mut costs = Map::new();
    for source in [base.at("costs"), saved.at("costs")] {
        if source.exists() {
            for (exercise, cost) in source.entries(problems) {
                costs.insert(exercise, cost.number(problems).into());
            }
        }
    }
    let mut bands = |name: &str| {
        let at = pick(name);
        let bands: Vec<Band> = at
            .items(problems)
            .iter()
            .map(|band| Band {
                max: band.at("max").number(problems),
                factor: band.at("factor").number(problems),
            })
            .collect();
        if at.exists() && bands.is_empty() {
            at.problem(problems, "must hold at least one band");
        }
        bands
    };
    let set_factors = bands("set_factors");
    let intensity_factors = bands("intensity_factors");
    SpinalPolicy {
        cap: pick("cap").number(problems),
        costs,
        set_factors,
        intensity_factors,
    }
}

fn thresholds(
    document: &Node,
    values: &Map<String, Value>,
    problems: &mut Problems,
) -> ThresholdPolicy {
    let load = document.at("load");
    let modifiers = document.at("modifiers");
    let continuity = document.at("continuity");
    // Rounding up would prescribe a load above the target RIR.
    let rounding = load.at("rounding").one_of(problems, &["down"]);
    let increments = load.at("per_exercise_increment_kg");
    let per_exercise_increment_kg = increments
        .entries(problems)
        .iter()
        .map(|(exercise, node)| (exercise.clone(), node.number(problems).into()))
        .collect();
    let window = load.at("e1rm_window_days").integer(problems);
    let robust = load.at("e1rm_robust_window_days");
    if robust.integer(problems) > window {
        // The median must not average over sets the outer window excluded.
        robust.problem(problems, "must not exceed e1rm_window_days");
    }
    let (reliable, usable) = (
        setting(values, "e1rm.max_reliable_reps").integer(problems),
        setting(values, "e1rm.max_usable_reps").integer(problems),
    );
    if reliable < 1 || reliable > usable {
        problems.push(
            PROFILE,
            "e1rm.max_reliable_reps",
            "e1rm.max_reliable_reps must not exceed e1rm.max_usable_reps",
        );
    }
    let load_adjustment = load_adjustment::read(
        &|name| setting(values, &format!("load_adjustment.{name}")),
        problems,
    );
    let number = |node: &Node, name: &str, problems: &mut Problems| node.at(name).number(problems);
    let integer =
        |node: &Node, name: &str, problems: &mut Problems| node.at(name).integer(problems);
    ThresholdPolicy {
        increment_kg: number(&load, "increment_kg", problems),
        per_exercise_increment_kg,
        rounding,
        e1rm_window_days: setting(values, "e1rm.window_days").integer(problems),
        e1rm_source: setting(values, "e1rm.source").text(problems),
        e1rm_robust_window_days: setting(values, "e1rm.robust_window_days").integer(problems),
        e1rm_max_reliable_reps: reliable,
        e1rm_max_usable_reps: usable,
        plausibility_enabled: setting(values, "e1rm.plausibility.enabled").boolean(problems),
        plausibility_reference_days: setting(values, "e1rm.plausibility.reference_days")
            .integer(problems),
        plausibility_min_sets: setting(values, "e1rm.plausibility.min_sets").integer(problems),
        plausibility_max_above_reference: setting(values, "e1rm.plausibility.max_above_reference")
            .number(problems),
        fatigue_load_multiplier: number(&modifiers, "fatigue_load_multiplier", problems),
        back_flare_erector_sets: integer(&modifiers, "back_flare_erector_sets", problems),
        back_flare_erector_added_kg: number(&modifiers, "back_flare_erector_added_kg", problems),
        back_flare_main_rir: integer(&modifiers, "back_flare_main_rir", problems),
        back_flare_mild_main_rir: integer(&modifiers, "back_flare_mild_main_rir", problems),
        core_min_factor: number(&modifiers, "core_min_factor", problems),
        core_max_factor: number(&modifiers, "core_max_factor", problems),
        automatic_load_stack_floor: number(&modifiers, "automatic_load_stack_floor", problems),
        continuity_short_days: integer(&continuity, "short_gap_days", problems),
        continuity_medium_days: integer(&continuity, "medium_gap_days", problems),
        continuity_long_days: integer(&continuity, "long_gap_days", problems),
        continuity_medium_multiplier: number(&continuity, "medium_load_multiplier", problems),
        continuity_long_multiplier: number(&continuity, "long_load_multiplier", problems),
        continuity_rir_bump: integer(&continuity, "rir_bump", problems),
        continuity_anchor_max_excess: number(&continuity, "anchor_max_excess", problems),
        load_adjustment,
    }
}

fn warmup(document: &Node, values: &Map<String, Value>, problems: &mut Problems) -> WarmupPolicy {
    let shipped: Vec<f64> = list_of(&document.at("percents"), Node::number, problems);
    let shipped_reps: Vec<i64> = list_of(&document.at("reps"), Node::integer, problems);
    if shipped.len() != shipped_reps.len() {
        document.at("percents").problem(
            problems,
            "warmup percents and reps must have the same length",
        );
    }
    if shipped
        .iter()
        .any(|percent| *percent <= 0.0 || *percent >= 1.0)
        || shipped_reps.iter().any(|reps| *reps <= 0)
    {
        document.at("percents").problem(
            problems,
            "warmup percents must be in (0, 1) and reps positive",
        );
    }
    let bar_kg = document.at("bar_kg").number(problems);
    if bar_kg < 0.0 {
        document
            .at("bar_kg")
            .problem(problems, "warmup bar weight must be non-negative");
    }
    WarmupPolicy {
        enabled: setting(values, "warmup.enabled").boolean(problems),
        percents: list_of(&setting(values, "warmup.percents"), Node::number, problems),
        reps: list_of(&setting(values, "warmup.reps"), Node::integer, problems),
        apply_to_essential: setting(values, "warmup.apply_to_essential").boolean(problems),
        bar_kg,
        bar_reps: document.at("bar_reps").integer_from(problems, 1),
    }
}

fn list_of<'a, T>(
    at: &Node<'a>,
    read: fn(&Node<'a>, &mut Problems) -> T,
    problems: &mut Problems,
) -> Vec<T> {
    at.items(problems)
        .iter()
        .map(|item| read(item, problems))
        .collect()
}

fn guard(
    document: &Node,
    overrides: &Map<String, Value>,
    known_patterns: &std::collections::BTreeSet<String>,
    problems: &mut Problems,
) -> GuardPolicy {
    let saved = Node::new(PROFILE, GUARD, overrides.get(GUARD));
    let pick = |name: &str| {
        let own = saved.at(name);
        if own.exists() {
            own
        } else {
            document.at(name)
        }
    };
    let windows_at = document.at("windows_days");
    let mut windows: Map<String, Value> = checks::GUARD_WINDOWS
        .iter()
        .map(|name| {
            let days = windows_at.at(name).integer_from(problems, 1);
            ((*name).to_string(), days.into())
        })
        .collect();
    for (name, node) in windows_at.entries(problems) {
        if !windows.contains_key(&name) {
            node.problem(problems, "is not a recovery window");
        }
    }
    let saved_windows = saved.at("windows_days");
    if saved_windows.exists() {
        for (name, node) in saved_windows.entries(problems) {
            windows.insert(name, node.integer(problems).into());
        }
    }
    let patterns_at = document.at("patterns");
    for (name, node) in patterns_at.entries(problems) {
        if name != "axial" && name != "upper" {
            node.problem(problems, "is not a pattern group of the recovery guard");
        }
    }
    let mut group = |name: &str| {
        let at = patterns_at.at(name);
        let mut listed: Vec<String> = Vec::new();
        for pattern in at.texts(problems) {
            if !known_patterns.contains(&pattern) {
                at.problem(
                    problems,
                    format!("'{pattern}' is not a pattern in the taxonomy"),
                );
            }
            if !listed.contains(&pattern) {
                listed.push(pattern);
            }
        }
        if at.exists() && listed.is_empty() {
            at.problem(problems, "must be a non-empty list");
        }
        listed
    };
    let (axial, upper) = (group("axial"), group("upper"));
    if axial.iter().any(|pattern| upper.contains(pattern)) {
        patterns_at.problem(problems, "recovery guard pattern groups overlap");
    }
    let qualifying_at = document.at("qualifying");
    for (name, node) in qualifying_at.entries(problems) {
        if !["rir", "min_reps", "max_reps"].contains(&name.as_str()) {
            node.problem(problems, "is not part of a qualifying set");
        }
    }
    let qualifying = QualifyingSet {
        rir: qualifying_at.at("rir").integer_from(problems, 0),
        min_reps: qualifying_at.at("min_reps").integer_from(problems, 1),
        max_reps: qualifying_at.at("max_reps").integer_from(problems, 1),
    };
    if qualifying.min_reps > qualifying.max_reps {
        qualifying_at.problem(problems, "min_reps must not exceed max_reps");
    }
    GuardPolicy {
        lookback_days: pick("lookback_days").integer(problems),
        active_back_symptom_days: pick("active_back_symptom_days").integer(problems),
        windows,
        patterns: GuardPatterns { axial, upper },
        qualifying,
    }
}

fn minimum_session(document: &Node, problems: &mut Problems) -> MinimumSessionPolicy {
    let targets_at = document.at("targets_minutes");
    let targets_minutes: Vec<i64> = targets_at
        .items(problems)
        .iter()
        .map(|item| item.integer_from(problems, 1))
        .collect();
    if targets_at.exists() && targets_minutes.is_empty() {
        targets_at.problem(problems, "minimum-session targets must be positive");
    }
    let default_at = document.at("default_target_minutes");
    let default_target_minutes = default_at.integer(problems);
    if default_at.exists() && !targets_minutes.contains(&default_target_minutes) {
        default_at.problem(
            problems,
            "default_target_minutes must be one of targets_minutes",
        );
    }
    let mut at_least_one = |name: &str| document.at(name).integer_from(problems, 1);
    MinimumSessionPolicy {
        default_target_minutes,
        accessory_floor_sets: at_least_one("accessory_floor_sets"),
        main_lift_floor_sets: at_least_one("main_lift_floor_sets"),
        set_seconds: at_least_one("set_seconds"),
        warmup_set_seconds: at_least_one("warmup_set_seconds"),
        pattern_history_days: at_least_one("pattern_history_days"),
        accessory_max_sets: at_least_one("accessory_max_sets"),
        targets_minutes,
    }
}

//! Full VBT target calibration from the bounded raw history.
//!
//! This is the one implementation of the target ladder the adapter
//! used to restate in Python: lift scope, family fallback and pooled
//! rep-count fallback, each with its stored bands and provenance.
//! The resolver also uses the winning medians for its per-lift VBT
//! component, so one calculation serves both.

use std::collections::{BTreeMap, BTreeSet};

use crate::dates::Date;
use crate::history::{
    mad, median, pooled_fit, rir_within, round4, solve_linear, vbt_frame, PooledFit, VbtHistory,
    VbtRow,
};
use crate::input::{HistorySet, VbtPolicy};
use crate::vbt::{
    VbtCalibrationOut, VbtFrameOut, VbtNoteOut, VbtParamsOut, VbtTargetOut, VBT_METHOD_VERSION,
};

const VBT_BAND_K: f64 = 2.0;
const VBT_MIN_RELATIVE_SPREAD: f64 = 0.05;
const VBT_MIN_FIT_R2: f64 = 0.5;

/// The recent-window and full-history target lookup used by the
/// resolver's per-lift velocity component.
pub(crate) struct VbtCalibration {
    recent: BTreeMap<(String, i64), f64>,
    full: BTreeMap<(String, i64), f64>,
}

impl VbtCalibration {
    pub(crate) fn lookup(&self, exercise_id: &str, reps: i64) -> Option<f64> {
        self.recent
            .get(&(exercise_id.to_string(), reps))
            .or_else(|| self.full.get(&(exercise_id.to_string(), reps)))
            .copied()
    }
}

pub(crate) struct VbtDerived {
    pub(crate) out: VbtCalibrationOut,
    pub(crate) lookup: VbtCalibration,
}

struct VbtLineFit {
    slope: f64,
    intercept: f64,
    rir_coef: Option<f64>,
    residual_mad: f64,
    r2: Option<f64>,
    load_min: f64,
    load_max: f64,
}

fn round2(value: f64) -> f64 {
    (value * 100.0).round_ties_even() / 100.0
}

fn round6(value: f64) -> f64 {
    (value * 1_000_000.0).round_ties_even() / 1_000_000.0
}

pub(crate) fn vbt_params(policy: &VbtPolicy) -> VbtParamsOut {
    VbtParamsOut {
        k: VBT_BAND_K,
        min_relative_spread: VBT_MIN_RELATIVE_SPREAD,
        reps_min: policy.reps_min,
        reps_max: policy.reps_max,
        min_sets_lift: policy.min_sets_lift,
        min_sessions_lift: policy.min_sessions_lift,
        min_sets_family: policy.min_sets_family,
        min_load_fraction: policy.min_load_fraction,
        min_distinct_loads: policy.min_distinct_loads,
        min_load_span: policy.min_load_span,
        min_distinct_reps: policy.min_distinct_reps,
        fit_rir_low: policy.fit_rir_low.get(),
        fit_rir_high: policy.fit_rir_high.get(),
        outlier_k: policy.outlier_k,
        outlier_min_group: policy.outlier_min_group,
        outlier_passes: policy.outlier_passes,
        pooled_min_sets_per_rep: policy.pooled_min_sets_per_rep,
    }
}

fn vbt_robust_band(centre: f64, spread: f64) -> (f64, f64) {
    let mut spread = spread;
    if VBT_MIN_RELATIVE_SPREAD > 0.0 {
        spread = spread.max(centre.abs() * VBT_MIN_RELATIVE_SPREAD);
    }
    (centre - VBT_BAND_K * spread, centre + VBT_BAND_K * spread)
}

fn vbt_line_fit<H: VbtHistory + ?Sized>(history: &H, group: &[&VbtRow<'_>]) -> Option<VbtLineFit> {
    let policy = history.vbt_policy();
    if group.len() < usize::try_from(policy.min_sets_lift).ok()? {
        return None;
    }
    let mut loads = Vec::with_capacity(group.len());
    for row in group {
        loads.push(row.set.load_kg?);
    }
    let loads_top = loads.iter().copied().fold(f64::MIN, f64::max);
    let loads_bottom = loads.iter().copied().fold(f64::MAX, f64::min);
    let distinct_loads: BTreeSet<u64> = loads.iter().map(|load| load.to_bits()).collect();
    if distinct_loads.len() < usize::try_from(policy.min_distinct_loads).ok()?
        || loads_top <= 0.0
        || (loads_top - loads_bottom) / loads_top < policy.min_load_span
    {
        return None;
    }
    let velocities: Vec<f64> = group
        .iter()
        .filter_map(|row| row.set.velocity_mps)
        .collect();
    if velocities.len() != group.len() {
        return None;
    }
    let rirs: Vec<f64> = group.iter().map(|row| row.set.rir.unwrap_or(0.0)).collect();
    let has_rir = rirs.iter().any(|rir| rir.total_cmp(&rirs[0]).is_ne());
    let width = 2 + usize::from(has_rir);
    let mut normal = vec![vec![0.0; width]; width];
    let mut rhs = vec![0.0; width];
    for index in 0..group.len() {
        let mut design = vec![1.0, loads[index]];
        if has_rir {
            design.push(rirs[index]);
        }
        for i in 0..width {
            rhs[i] += design[i] * velocities[index];
            for j in 0..width {
                normal[i][j] += design[i] * design[j];
            }
        }
    }
    let beta = solve_linear(normal, rhs)?;
    let slope = beta[1];
    if !slope.is_finite() || slope >= 0.0 {
        return None;
    }
    let intercept = beta[0];
    let rir_coef = if has_rir { Some(beta[2]) } else { None };
    let mut residuals = Vec::with_capacity(velocities.len());
    for index in 0..group.len() {
        let predicted = intercept + slope * loads[index] + rir_coef.unwrap_or(0.0) * rirs[index];
        residuals.push(velocities[index] - predicted);
    }
    let residual_mad = mad(&residuals)?;
    if !residual_mad.is_finite() {
        return None;
    }
    let sse = residuals
        .iter()
        .map(|residual| residual * residual)
        .sum::<f64>();
    #[allow(clippy::cast_precision_loss)]
    let mean = velocities.iter().sum::<f64>() / velocities.len() as f64;
    let total = velocities
        .iter()
        .map(|value| (value - mean) * (value - mean))
        .sum::<f64>();
    let r2 = if total > 0.0 {
        let value = 1.0 - sse / total;
        if value.is_finite() {
            Some(value)
        } else {
            None
        }
    } else {
        None
    };
    Some(VbtLineFit {
        slope,
        intercept,
        rir_coef,
        residual_mad,
        r2,
        load_min: loads_bottom,
        load_max: loads_top,
    })
}

fn group_counts(group: &[&VbtRow<'_>]) -> (u32, u32, u32) {
    let dates: BTreeSet<&str> = group.iter().map(|row| row.set.date.as_str()).collect();
    let loads: BTreeSet<u64> = group
        .iter()
        .filter_map(|row| row.set.load_kg.map(f64::to_bits))
        .collect();
    (
        u32::try_from(group.len()).unwrap_or(u32::MAX),
        u32::try_from(dates.len()).unwrap_or(u32::MAX),
        u32::try_from(loads.len()).unwrap_or(u32::MAX),
    )
}

fn target_from_group<H: VbtHistory + ?Sized>(
    history: &H,
    group: &[&VbtRow<'_>],
    exercise_id: &str,
    reps: i64,
    scope: &str,
    family: Option<&str>,
) -> Option<VbtTargetOut> {
    let band = history
        .vbt_policy()
        .target_rir_by_exercise
        .get(exercise_id)?;
    let in_band: Vec<&VbtRow<'_>> = group
        .iter()
        .copied()
        .filter(|row| rir_within(row.set.rir, band.min, band.max))
        .collect();
    let matched = !in_band.is_empty();
    let sample = if matched { in_band } else { group.to_vec() };
    let velocities: Vec<f64> = sample
        .iter()
        .filter_map(|row| row.set.velocity_mps)
        .collect();
    if velocities.is_empty() {
        return None;
    }
    let centre = median(&velocities)?;
    if !centre.is_finite() {
        return None;
    }
    let spread = mad(&velocities).unwrap_or(0.0);
    let (low, high) = vbt_robust_band(centre, spread);
    let line = vbt_line_fit(history, group);
    let mut fit_quality = None;
    let mut r2_out = None;
    if let Some(line) = &line {
        if let Some(r2) = line.r2 {
            if r2.is_finite() {
                r2_out = Some(round4(r2));
            }
        }
        fit_quality = Some(
            if r2_out.is_some_and(|value| value >= VBT_MIN_FIT_R2) {
                "ok"
            } else {
                "weak"
            }
            .to_string(),
        );
    }
    let dates: BTreeSet<&str> = group.iter().map(|row| row.set.date.as_str()).collect();
    let n_sessions = u32::try_from(dates.len()).unwrap_or(u32::MAX);
    let window_start = dates.iter().next().map(|value| (*value).to_string());
    Some(VbtTargetOut {
        exercise_id: exercise_id.to_string(),
        scope: scope.to_string(),
        rep_count: u32::try_from(reps).ok()?,
        rir_band: (band.min.get(), band.max.get()),
        velocity_median: Some(round4(centre)),
        velocity_low: Some(round4(low)),
        velocity_high: Some(round4(high)),
        n_sets: u32::try_from(group.len()).unwrap_or(u32::MAX),
        n_sessions,
        velocity_mad: Some(round4(spread)),
        vbt_family: family.map(str::to_string),
        source: "computed".to_string(),
        method_version: VBT_METHOD_VERSION.to_string(),
        velocity_slope: line.as_ref().map(|fit| round6(fit.slope)),
        velocity_intercept: line.as_ref().map(|fit| round4(fit.intercept)),
        velocity_rir_coef: line.as_ref().and_then(|fit| fit.rir_coef.map(round4)),
        velocity_residual_mad: line.as_ref().map(|fit| round4(fit.residual_mad)),
        load_min: line.as_ref().map(|fit| round2(fit.load_min)),
        load_max: line.as_ref().map(|fit| round2(fit.load_max)),
        fit_method: if line.is_some() { "line" } else { "median" }.to_string(),
        velocity_rep_coef: None,
        reps_min: None,
        reps_max: None,
        velocity_r2: r2_out,
        fit_quality,
        median_rir_matched: matched,
        window_start,
    })
}

fn pooled_target<H: VbtHistory + ?Sized>(
    history: &H,
    exercise_id: &str,
    rep: i64,
    pooled: &PooledFit,
    family: Option<&str>,
) -> Option<VbtTargetOut> {
    let band = history
        .vbt_policy()
        .target_rir_by_exercise
        .get(exercise_id)?;
    let rir_mid = f64::midpoint(f64::from(band.min.get()), f64::from(band.max.get()));
    let value = pooled.intercept
        + pooled.slope * pooled.reference_load
        + pooled.rep_coef * f64::from(u32::try_from(rep).ok()?)
        + pooled.rir_coef.unwrap_or(0.0) * rir_mid;
    if !value.is_finite() || value <= 0.0 {
        return None;
    }
    let half = if pooled.residual_mad > 0.0 {
        2.0 * pooled.residual_mad
    } else {
        (value * 0.05).max(0.02)
    };
    let r2_out = pooled.r2.filter(|value| value.is_finite()).map(round4);
    let fit_quality = if r2_out.is_some_and(|value| value >= VBT_MIN_FIT_R2) {
        "ok"
    } else {
        "weak"
    };
    Some(VbtTargetOut {
        exercise_id: exercise_id.to_string(),
        scope: "lift".to_string(),
        rep_count: u32::try_from(rep).ok()?,
        rir_band: (band.min.get(), band.max.get()),
        velocity_median: Some(round4(value)),
        velocity_low: Some(round4(value - half)),
        velocity_high: Some(round4(value + half)),
        n_sets: pooled.n_sets,
        n_sessions: pooled.n_sessions,
        velocity_mad: Some(round4(pooled.residual_mad)),
        vbt_family: family.map(str::to_string),
        source: "computed".to_string(),
        method_version: VBT_METHOD_VERSION.to_string(),
        velocity_slope: Some(round6(pooled.slope)),
        velocity_intercept: Some(round4(pooled.intercept)),
        velocity_rir_coef: pooled.rir_coef.map(round4),
        velocity_residual_mad: Some(round4(pooled.residual_mad)),
        load_min: Some(round2(pooled.load_min)),
        load_max: Some(round2(pooled.load_max)),
        fit_method: "pooled".to_string(),
        velocity_rep_coef: Some(round6(pooled.rep_coef)),
        reps_min: u32::try_from(pooled.reps_min).ok(),
        reps_max: u32::try_from(pooled.reps_max).ok(),
        velocity_r2: r2_out,
        fit_quality: Some(fit_quality.to_string()),
        median_rir_matched: pooled.rir_coef.is_some(),
        window_start: Some(pooled.window_start.clone()),
    })
}

fn note(
    exercise_id: &str,
    reps: i64,
    group: &[&VbtRow<'_>],
    policy: &VbtPolicy,
    reason: &str,
) -> VbtNoteOut {
    let (sets, sessions, distinct_loads) = group_counts(group);
    VbtNoteOut {
        exercise_id: exercise_id.to_string(),
        rep_count: u32::try_from(reps).unwrap_or(0),
        sets,
        sessions,
        distinct_loads,
        needs_sets: policy.min_sets_lift,
        needs_sessions: policy.min_sessions_lift,
        reason: reason.to_string(),
    }
}

fn calibrate_targets<H: VbtHistory + ?Sized>(history: &H, frame: &[VbtRow<'_>]) -> VbtFrameOut {
    let policy = history.vbt_policy();
    let mut targets: Vec<VbtTargetOut> = Vec::new();
    let mut notes: Vec<VbtNoteOut> = Vec::new();
    let mut lift_groups: BTreeMap<(String, i64), Vec<&VbtRow<'_>>> = BTreeMap::new();
    for row in frame {
        lift_groups
            .entry((row.set.exercise_id.clone(), row.reps))
            .or_default()
            .push(row);
    }
    for ((exercise_id, reps), group) in &lift_groups {
        let target = target_from_group(
            history,
            group,
            exercise_id,
            *reps,
            "lift",
            Some(group[0].family),
        );
        if target.is_none() {
            notes.push(note(exercise_id, *reps, group, policy, "no_fit"));
            continue;
        }
        let sessions = group
            .iter()
            .map(|row| row.set.date.as_str())
            .collect::<BTreeSet<_>>()
            .len();
        if group.len() < usize::try_from(policy.min_sets_lift).unwrap_or(usize::MAX) {
            notes.push(note(exercise_id, *reps, group, policy, "too_few_sets"));
        } else if sessions < usize::try_from(policy.min_sessions_lift).unwrap_or(usize::MAX) {
            notes.push(note(exercise_id, *reps, group, policy, "too_few_sessions"));
        } else if let Some(target) = target {
            targets.push(target);
        }
    }
    let mut covered: BTreeSet<(String, i64)> = targets
        .iter()
        .map(|target| (target.exercise_id.clone(), i64::from(target.rep_count)))
        .collect();
    let mut family_groups: BTreeMap<(String, i64), Vec<&VbtRow<'_>>> = BTreeMap::new();
    for row in frame {
        family_groups
            .entry((row.family.to_string(), row.reps))
            .or_default()
            .push(row);
    }
    for ((family, reps), group) in &family_groups {
        if group.len() < usize::try_from(policy.min_sets_family).unwrap_or(usize::MAX) {
            continue;
        }
        let members: BTreeSet<&str> = group
            .iter()
            .map(|row| row.set.exercise_id.as_str())
            .collect();
        for exercise_id in members {
            if covered.contains(&(exercise_id.to_string(), *reps)) {
                continue;
            }
            if let Some(target) =
                target_from_group(history, group, exercise_id, *reps, "family", Some(family))
            {
                covered.insert((target.exercise_id.clone(), i64::from(target.rep_count)));
                targets.push(target);
            }
        }
    }
    let mut by_exercise: BTreeMap<String, Vec<&VbtRow<'_>>> = BTreeMap::new();
    for row in frame {
        by_exercise
            .entry(row.set.exercise_id.clone())
            .or_default()
            .push(row);
    }
    for (exercise_id, group) in &by_exercise {
        let Some(pooled) = pooled_fit(history, group) else {
            continue;
        };
        let family = group[0].family;
        let start = i64::from(policy.reps_min.max(1));
        let end = i64::from(policy.reps_max);
        for reps in start..=end {
            if covered.contains(&(exercise_id.clone(), reps)) {
                continue;
            }
            if let Some(target) = pooled_target(history, exercise_id, reps, &pooled, Some(family)) {
                covered.insert((target.exercise_id.clone(), i64::from(target.rep_count)));
                targets.push(target);
            }
        }
    }
    VbtFrameOut {
        targets,
        excluded: BTreeMap::new(),
        params: vbt_params(policy),
        notes,
    }
}

fn lookup_map(frame: &VbtFrameOut) -> BTreeMap<(String, i64), f64> {
    let mut ranked: BTreeMap<(String, i64), (u8, f64)> = BTreeMap::new();
    for target in &frame.targets {
        let Some(median) = target.velocity_median else {
            continue;
        };
        if target.scope == "none" || median == 0.0 {
            continue;
        }
        let rank = match target.scope.as_str() {
            "lift" => 0,
            "family" => 1,
            "lift_pooled" => 2,
            "family_pooled" => 3,
            _ => 4,
        };
        let key = (target.exercise_id.clone(), i64::from(target.rep_count));
        let replace = ranked.get(&key).is_none_or(|(current, _)| rank < *current);
        if replace {
            ranked.insert(key, (rank, median));
        }
    }
    ranked
        .into_iter()
        .map(|(key, (_, median))| (key, median))
        .collect()
}

pub(crate) fn derive_vbt<H: VbtHistory + ?Sized>(history: &H, session_date: Date) -> VbtDerived {
    let rows: Vec<&HistorySet> = history
        .vbt_sets()
        .iter()
        .filter(|set| Date::parse_prefix(&set.date).is_some_and(|date| date <= session_date))
        .collect();
    let cutoff = session_date.add_days(-i64::from(history.vbt_policy().window_days));
    let recent_rows: Vec<&HistorySet> = rows
        .iter()
        .filter(|set| Date::parse_prefix(&set.date).is_some_and(|date| date >= cutoff))
        .copied()
        .collect();
    let full = calibrate_targets(history, &vbt_frame(history, &rows));
    let recent = if recent_rows.is_empty() || recent_rows.len() == rows.len() {
        None
    } else {
        Some(calibrate_targets(
            history,
            &vbt_frame(history, &recent_rows),
        ))
    };
    let out = VbtCalibrationOut {
        recent,
        window_days: history.vbt_policy().window_days,
        full,
    };
    let lookup = VbtCalibration {
        recent: out.recent.as_ref().map_or_default(lookup_map),
        full: lookup_map(&out.full),
    };
    VbtDerived { out, lookup }
}

/// An empty calibration used only when a caller resolves an unprepared
/// test document that has no derived VBT state.
pub(crate) fn empty_calibration(policy: &VbtPolicy) -> VbtCalibrationOut {
    VbtCalibrationOut {
        recent: None,
        window_days: policy.window_days,
        full: VbtFrameOut {
            targets: Vec::new(),
            excluded: BTreeMap::new(),
            params: vbt_params(policy),
            notes: Vec::new(),
        },
    }
}

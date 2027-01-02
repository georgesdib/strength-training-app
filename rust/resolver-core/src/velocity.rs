//! Which velocity target each prescribed item carries (#157 C1).
//!
//! The calibration is fitted in `history`/`vbt_targets`. Here the core
//! decides, for one final prescription, which rep counts get a target,
//! which frame and scope each comes from and the values to print. The
//! host adds provenance and the content-addressed calibration id.

use std::collections::BTreeSet;

use crate::input::ResolverInput;
use crate::output::{VelocityFrame, VelocityOut, VelocityPick};
use crate::vbt::{VbtCalibrationOut, VbtTargetOut};

/// The final prescription one item is printed with.
pub(crate) struct Prescribed<'a> {
    pub exercise_id: &'a str,
    pub reps_low: u32,
    pub reps_high: u32,
    pub load_kg: Option<f64>,
    /// `None` takes the middle of the target's RIR band.
    pub rir: Option<u32>,
}

/// Same rounding as the printed figures (correctly rounded, ties even).
fn round4(value: f64) -> f64 {
    format!("{value:.4}").parse().unwrap_or(value)
}

fn scope_rank(scope: &str) -> u8 {
    match scope {
        "lift" => 0,
        "family" => 1,
        "lift_pooled" => 2,
        "family_pooled" => 3,
        _ => 9,
    }
}

/// Recent window first, all history as the fallback (DEC-VBT-14).
fn lookup<'a>(
    calibration: &'a VbtCalibrationOut,
    exercise_id: &str,
    reps: u32,
) -> Option<(VelocityFrame, &'a VbtTargetOut)> {
    let find = |targets: &'a [VbtTargetOut]| {
        targets
            .iter()
            .filter(|target| {
                target.exercise_id == exercise_id
                    && target.rep_count == reps
                    && target.scope != "none"
                    && target.velocity_median.is_some()
            })
            .min_by_key(|target| scope_rank(&target.scope))
    };
    calibration
        .recent
        .as_ref()
        .and_then(|frame| find(&frame.targets))
        .map(|target| (VelocityFrame::Recent, target))
        .or_else(|| find(&calibration.full.targets).map(|target| (VelocityFrame::Full, target)))
}

/// The value at the prescribed load and RIR, else the median band.
fn pick(frame: VelocityFrame, target: &VbtTargetOut, item: &Prescribed<'_>) -> VelocityPick {
    let stated = |target_mps: f64, low_mps, high_mps, basis: &str| VelocityPick {
        frame,
        scope: target.scope.clone(),
        rep_count: target.rep_count,
        target_mps,
        low_mps,
        high_mps,
        basis: basis.to_string(),
    };
    let fallback = || {
        stated(
            target.velocity_median.unwrap_or_default(),
            target.velocity_low,
            target.velocity_high,
            if target.median_rir_matched {
                "median"
            } else {
                "median_off_band"
            },
        )
    };
    let method = target.fit_method.as_str();
    if method != "line" && method != "pooled" {
        return fallback();
    }
    let (Some(slope), Some(intercept), Some(load)) = (
        target.velocity_slope,
        target.velocity_intercept,
        item.load_kg,
    ) else {
        return fallback();
    };
    let rir = item.rir.map_or_else(
        || f64::from(target.rir_band.0 + target.rir_band.1) / 2.0,
        f64::from,
    );
    if !(0.0..=4.0).contains(&rir) {
        return fallback();
    }
    let reps = target.rep_count;
    let value = intercept
        + slope * load
        + target.velocity_rir_coef.unwrap_or(0.0) * rir
        + target.velocity_rep_coef.unwrap_or(0.0) * f64::from(reps);
    if !value.is_finite() || value <= 0.0 {
        return fallback();
    }
    let mut half = 2.0 * target.velocity_residual_mad.unwrap_or(0.0);
    if half <= 0.0 {
        half = f64::max(0.02, value * 0.05);
    }
    let outside_loads = match (target.load_min, target.load_max) {
        (Some(low), Some(high)) => Some(!(low..=high).contains(&load)),
        _ => None,
    };
    let basis = if method == "pooled" {
        let outside_reps = matches!(
            (target.reps_min, target.reps_max),
            (Some(low), Some(high)) if !(low..=high).contains(&reps)
        );
        if outside_reps || outside_loads == Some(true) {
            "pooled_extrapolated"
        } else {
            "pooled"
        }
    } else if outside_loads == Some(false) {
        "line"
    } else {
        // A line is never printed outside its fitted load range.
        return fallback();
    };
    stated(
        round4(value),
        Some(round4(value - half)),
        Some(round4(value + half)),
        basis,
    )
}

/// Whether one pooled target already resolves every prescribed rep count.
fn pooled_covers(target: &VbtTargetOut, item: &Prescribed<'_>) -> bool {
    target.fit_method.split('_').next() == Some("pooled")
        && target.velocity_rep_coef.is_some()
        && matches!(
            (target.reps_min, target.reps_max),
            (Some(low), Some(high)) if low <= item.reps_low && item.reps_high <= high
        )
}

/// The targets one item carries. `None` when it carries none and none
/// was withheld.
pub(crate) fn choose(input: &ResolverInput, item: &Prescribed<'_>) -> Option<VelocityOut> {
    let calibration = input.derived_vbt.as_ref()?;
    if input
        .history
        .vbt_policy
        .unreliable_exercises
        .iter()
        .any(|id| id == item.exercise_id)
    {
        return Some(VelocityOut {
            withheld: true,
            targets: Vec::new(),
            unavailable_reps: Vec::new(),
        });
    }
    // DEC-VBT-16: the lowest allowed rep count that resolves leads.
    let (frame, primary) = (item.reps_low..=item.reps_high)
        .find_map(|reps| lookup(calibration, item.exercise_id, reps))?;
    let mut targets = vec![pick(frame, primary, item)];
    let mut unavailable_reps = Vec::new();
    if item.reps_high > item.reps_low && !pooled_covers(primary, item) {
        let mut noted = BTreeSet::new();
        for frame in std::iter::once(&calibration.full).chain(calibration.recent.as_ref()) {
            for note in &frame.notes {
                if note.exercise_id == item.exercise_id {
                    noted.insert(note.rep_count);
                }
            }
        }
        for reps in item.reps_low..=item.reps_high {
            match lookup(calibration, item.exercise_id, reps) {
                Some((frame, target)) => {
                    if reps != primary.rep_count {
                        targets.push(pick(frame, target, item));
                    }
                }
                None => {
                    if noted.contains(&reps) {
                        unavailable_reps.push(reps);
                    }
                }
            }
        }
    }
    Some(VelocityOut {
        withheld: false,
        targets,
        unavailable_reps,
    })
}

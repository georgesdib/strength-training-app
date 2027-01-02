//! Resolution pipeline: eligibility → dwell → search → evaluator.
//!
//! [`resolve_document`] is the whole P1 selection core. It either
//! returns a valid assignment with first-class diagnostics, or a
//! typed infeasibility naming the hard constraint and slot — the
//! caller decides the fallback; the algorithm never quietly
//! improvises. When the accessory-only rescue is enabled
//! (schema v15, issue #105) and no eligible main lift exists,
//! essential slots are omitted with an explicit warning and
//! accessory sets fill toward the YAML target within the
//! per-slot/volume/spinal/time caps; if even that session is
//! infeasible the typed infeasibility says the rescue was
//! attempted. Infeasibility otherwise covers a required
//! pattern that cannot be covered by the slots that remain, the
//! spinal cap, or a node budget that bound before any complete
//! assignment was reached. A non-main slot/group with an empty
//! eligible pool is omitted with a warning instead — the
//! injury-modified-session principle (DEC-RESOLVER-38): the athlete
//! keeps the main lift and every safe slot, and required patterns
//! only the omitted slots could cover are relaxed with a warning,
//! never silently.
//!
//! P2 computes modifiers, loads, top-set structure and warm-ups once
//! for the winning assignment — never inside search evaluation
//! (benchmark constraint). Unknown e1RM is a null load plus
//! `needs_load_basis`, never invented.

use crate::eligibility;
use crate::evaluator;
use crate::input::{
    BackFlarePolicy, Candidate, ContinuityBandStatus, DoseCeiling, ExposureSignal, FlareSeverity,
    ResolverInput, Role, MAX_FLARE_LEVEL, SUPPORTED_SCHEMA_VERSION,
};
use crate::output::{
    AccessoryFillEntry, AccessoryOnlyOutcome, AccessoryOnlyStatus, AccessoryShapeOutcome,
    AdapterFacts, CandidateFact, Diagnostics, DwellOrdering, Exclusion, Infeasibility,
    InfeasibleConstraint, ResolverOutput, SearchStats, SlotAssignment, TopSetStatus, Warning,
};
use crate::role_quality::Chosen;
use crate::search;
use crate::ResolveError;
use crate::{dwell, loads, modifiers, programme, session_fit, time, top_set, volume, warmup};

fn invalid(message: String) -> ResolveError {
    ResolveError::InvalidInput { message }
}

/// The prepared candidate facts the Python adapter no longer re-derives.
fn adapter_facts(input: &ResolverInput) -> AdapterFacts {
    AdapterFacts {
        candidates: input
            .slots
            .iter()
            .flat_map(|slot| {
                slot.candidates.iter().map(|candidate| CandidateFact {
                    slot_id: slot.id.clone(),
                    exercise_id: candidate.exercise_id.clone(),
                    suitability: candidate.suitability,
                    vetoed: candidate.vetoed,
                    pattern_disabled: candidate.pattern_disabled,
                    injury_excluded: candidate.injury_excluded,
                    power_work: slot.scheme.power
                        || candidate.pattern.as_ref().is_some_and(|pattern| {
                            input
                                .safety
                                .patterns
                                .get(pattern)
                                .is_some_and(|entry| entry.power)
                        }),
                    e1rm_basis: candidate.e1rm_basis.clone(),
                    load_fact: candidate.load_fact.clone(),
                })
            })
            .collect(),
        vbt: input
            .derived_vbt
            .clone()
            .unwrap_or_else(|| crate::vbt_targets::empty_calibration(&input.history.vbt_policy)),
    }
}

/// The load and RIR of the group a structured item is summarised by.
fn final_group(block: &crate::output::TopSetBlock) -> Option<(Option<f64>, Option<u32>)> {
    if block.status != TopSetStatus::Applied {
        return None;
    }
    let top = block.top_set.as_ref()?;
    let group = block.back_offs.last().unwrap_or(top);
    Some((group.load_kg, group.rir.map(u32::from)))
}

/// Spinal band-factor checks shared with the read-only spinal document.
pub(crate) fn validate_spinal_bands(
    set_factors: &[crate::input::BandFactor],
    intensity_factors: &[crate::input::BandFactor],
) -> Result<(), ResolveError> {
    if set_factors.is_empty() || intensity_factors.is_empty() {
        return Err(invalid(
            "spinal set_factors/intensity_factors must be supplied (YAML policy, issue #105)"
                .to_string(),
        ));
    }
    for band in set_factors.iter().chain(intensity_factors.iter()) {
        check_finite("spinal.band.max", band.max)?;
        check_finite("spinal.band.factor", band.factor)?;
        if band.factor < 0.0 {
            return Err(invalid(
                "spinal band factor must not be negative".to_string(),
            ));
        }
    }
    Ok(())
}

fn check_finite(name: &str, value: f64) -> Result<(), ResolveError> {
    if value.is_finite() {
        Ok(())
    } else {
        Err(invalid(format!("{name} must be finite, got {value}")))
    }
}

/// Continuity tier checks shared by the session and read-only documents.
pub(crate) fn validate_continuity_tiers(
    short_gap_days: u32,
    medium_gap_days: u32,
    long_gap_days: u32,
    medium_multiplier: f64,
    long_multiplier: f64,
) -> Result<(), ResolveError> {
    if short_gap_days == 0 || short_gap_days >= medium_gap_days || medium_gap_days >= long_gap_days
    {
        return Err(invalid(
            "continuity gap cut-points must satisfy 0 < short < medium < long".to_string(),
        ));
    }
    for (name, value) in [("medium", medium_multiplier), ("long", long_multiplier)] {
        if !value.is_finite() || value <= 0.0 || value > 1.0 {
            return Err(invalid(format!(
                "continuity {name} multiplier must be finite, positive and at most 1.0"
            )));
        }
    }
    Ok(())
}

/// Structural validation beyond serde decoding: duplicate ids,
/// dangling choose-one references and out-of-range facts are invalid
/// input, not infeasibility — the document itself is malformed.
#[allow(clippy::too_many_lines)]
fn validate_slots(input: &ResolverInput) -> Result<Vec<&str>, ResolveError> {
    let mut slot_ids: Vec<&str> = Vec::new();
    for slot in &input.slots {
        if slot.id.is_empty() || slot_ids.contains(&slot.id.as_str()) {
            return Err(invalid(format!("duplicate or empty slot id {:?}", slot.id)));
        }
        slot_ids.push(&slot.id);
        if slot.scheme.sets == 0 {
            return Err(invalid(format!("slot {} has zero sets", slot.id)));
        }
        if slot.scheme.reps_low > slot.scheme.reps_high {
            return Err(invalid(format!(
                "slot {} reps_low exceeds reps_high",
                slot.id
            )));
        }
        if let Some(dup) = &slot.dup {
            if dup.reps_low == 0
                || dup.reps_low > dup.reps_high
                || dup.fallback_reps_low == 0
                || dup.fallback_reps_low > dup.fallback_reps_high
                || dup.scheme_name.is_empty()
                || dup.fallback_name.is_empty()
                || dup.layer.is_empty()
            {
                return Err(invalid(format!("slot {} dup scheme is malformed", slot.id)));
            }
        }
        if let (Some(low), Some(high)) = (slot.scheme.rir_low, slot.scheme.rir_high) {
            if low > high {
                return Err(invalid(format!(
                    "slot {} rir_low exceeds rir_high",
                    slot.id
                )));
            }
        }
        let mut candidate_ids: Vec<&str> = Vec::new();
        for candidate in &slot.candidates {
            if candidate.exercise_id.is_empty()
                || candidate_ids.contains(&candidate.exercise_id.as_str())
            {
                return Err(invalid(format!(
                    "duplicate or empty candidate id {:?} in slot {}",
                    candidate.exercise_id, slot.id
                )));
            }
            candidate_ids.push(&candidate.exercise_id);
            // Typed load facts (schema v15): an inconsistent or
            // unsupported shape is malformed input, refused
            // explicitly — never resolved on a guessed load.
            loads::validate_load_fact(slot, candidate).map_err(invalid)?;
            if let Some(cost) = candidate.spinal_cost {
                check_finite("spinal_cost", cost)?;
                if cost < 0.0 {
                    return Err(invalid(format!(
                        "spinal_cost of {} is negative",
                        candidate.exercise_id
                    )));
                }
            }
            if let Some(stimulus) = candidate.stimulus_rating {
                if !(1..=3).contains(&stimulus) {
                    return Err(invalid(format!(
                        "stimulus_rating of {} must be 1..=3",
                        candidate.exercise_id
                    )));
                }
            }
            if let Some(tax) = candidate.selection_tax {
                for (axis, value) in [
                    ("axial", tax.axial),
                    ("systemic", tax.systemic),
                    ("skill", tax.skill),
                    ("rom", tax.rom),
                ] {
                    if !(1..=3).contains(&value) {
                        return Err(invalid(format!(
                            "selection_tax.{axis} of {} must be 1..=3",
                            candidate.exercise_id
                        )));
                    }
                }
            }
            check_finite("rounding_increment_kg", candidate.rounding_increment_kg)?;
            if candidate.rounding_increment_kg <= 0.0 {
                return Err(invalid(format!(
                    "rounding_increment_kg of {} must be positive",
                    candidate.exercise_id
                )));
            }
            if let Some(window) = candidate.rir_window {
                if window.min > window.max {
                    return Err(invalid(format!(
                        "rir_window of {} is malformed",
                        candidate.exercise_id
                    )));
                }
            }
            check_finite("decay_factor", candidate.decay_factor)?;
            if candidate.decay_factor <= 0.0 || candidate.decay_factor > 1.0 {
                return Err(invalid(format!(
                    "decay_factor of {} must be within (0, 1]",
                    candidate.exercise_id
                )));
            }
            if let Some(exposure) = &candidate.exposure {
                if let Some(intensity) = exposure.intensity {
                    check_finite("exposure.intensity", intensity)?;
                }
            }
        }
    }
    Ok(slot_ids)
}

fn validate_groups(input: &ResolverInput, slot_ids: &[&str]) -> Result<(), ResolveError> {
    let mut grouped: Vec<&str> = Vec::new();
    let mut group_ids: Vec<&str> = Vec::new();
    for group in &input.choose_one_groups {
        if group.id.is_empty() || group_ids.contains(&group.id.as_str()) {
            return Err(invalid(format!(
                "duplicate or empty choose-one group id {:?}",
                group.id
            )));
        }
        group_ids.push(&group.id);
        if group.slot_ids.is_empty() {
            return Err(invalid(format!(
                "choose-one group {} has no alternatives",
                group.id
            )));
        }
        for slot_id in &group.slot_ids {
            if !slot_ids.contains(&slot_id.as_str()) {
                return Err(invalid(format!(
                    "choose-one group {} references unknown slot {slot_id}",
                    group.id
                )));
            }
            if grouped.contains(&slot_id.as_str()) {
                return Err(invalid(format!(
                    "slot {slot_id} belongs to more than one choose-one group"
                )));
            }
            grouped.push(slot_id);
        }
    }
    Ok(())
}

#[allow(clippy::too_many_lines)]
fn validate_constraints(input: &ResolverInput) -> Result<(), ResolveError> {
    let spinal = &input.constraints.spinal;
    check_finite("spinal.cap", spinal.cap)?;
    check_finite("spinal.spent", spinal.spent)?;
    if spinal.cap < 0.0 || spinal.spent < 0.0 {
        return Err(invalid("spinal cap/spent must not be negative".to_string()));
    }
    validate_spinal_bands(&spinal.set_factors, &spinal.intensity_factors)?;
    let volume = &input.constraints.volume;
    let mut groups: Vec<&str> = Vec::new();
    for group in &volume.groups {
        if groups.contains(&group.group.as_str()) {
            return Err(invalid(format!("duplicate volume group {}", group.group)));
        }
        groups.push(&group.group);
        check_finite("volume.target_sets", group.target_sets)?;
        check_finite("volume.done_sets", group.done_sets)?;
        if group.target_sets < 0.0 || group.done_sets < 0.0 {
            return Err(invalid(format!(
                "volume group {} has negative target/done",
                group.group
            )));
        }
    }
    check_finite("volume.band_low_total_sets", volume.band_low_total_sets)?;
    check_finite("volume.band_high_total_sets", volume.band_high_total_sets)?;
    check_finite("volume.tolerance", volume.tolerance)?;
    check_finite("volume.band_min_sets", volume.band_min_sets)?;
    if volume.band_low_total_sets > volume.band_high_total_sets
        || volume.tolerance < 0.0
        || volume.band_min_sets < 0.0
    {
        return Err(invalid("volume band/tolerance is malformed".to_string()));
    }
    check_finite("dwell.tau", input.settings.dwell.tau)?;
    check_finite("dwell.probability", input.settings.dwell.probability)?;
    check_finite(
        "dwell.exploration_floor",
        input.settings.dwell.exploration_floor,
    )?;
    if !(0.0..=1.0).contains(&input.settings.dwell.exploration_floor) {
        return Err(invalid(
            "dwell.exploration_floor must be within 0..=1".to_string(),
        ));
    }
    if !(0.0..=1.0).contains(&input.settings.dwell.probability) {
        return Err(invalid(
            "dwell.probability must be within 0..=1".to_string(),
        ));
    }
    // Criterion order is supplied policy (resolver-role-quality
    // YAML); an empty order for a scored role is malformed, never
    // a compiled canonical order.
    let criteria = &input.settings.role_quality.criteria;
    for (role, order) in [
        ("main", &criteria.main),
        ("secondary", &criteria.secondary),
        ("accessory", &criteria.accessory),
    ] {
        if order.is_empty() {
            return Err(invalid(format!(
                "role_quality.criteria.{role} must supply the criterion order"
            )));
        }
    }
    for (region, weights) in &input.settings.injury_preference.region_weights {
        for (dimension, weight) in weights {
            check_finite("injury region weight", *weight)?;
            if *weight < 0.0 {
                return Err(invalid(format!(
                    "injury weight {region}/{dimension} is negative"
                )));
            }
        }
    }
    for value in input.settings.injury_preference.level_values.values() {
        check_finite("injury level value", *value)?;
    }
    // The neutral injury value is supplied policy (YAML
    // injury-preference levels.unknown via the exporter), never a
    // compiled fallback: an active preference must carry it.
    let injury = &input.settings.injury_preference;
    if injury.enabled
        && !injury.active_regions.is_empty()
        && !injury.level_values.contains_key("unknown")
    {
        return Err(invalid(
            "injury_preference.level_values must carry the supplied unknown value".to_string(),
        ));
    }
    check_finite("time.set_seconds", input.settings.time.set_seconds)?;
    check_finite(
        "time.warmup_estimate_minutes",
        input.settings.time.warmup_estimate_minutes,
    )?;
    check_finite(
        "time.warmup_set_seconds",
        input.settings.time.warmup_set_seconds,
    )?;
    let m = &input.settings.modifiers;
    for (name, value) in [
        ("modifiers.flare_load_multiplier", m.flare_load_multiplier),
        (
            "modifiers.continuity_medium_multiplier",
            m.continuity_medium_multiplier,
        ),
        (
            "modifiers.continuity_long_multiplier",
            m.continuity_long_multiplier,
        ),
        ("modifiers.min_factor", m.min_factor),
        ("modifiers.max_factor", m.max_factor),
    ] {
        check_finite(name, value)?;
        if value <= 0.0 {
            return Err(invalid(format!("{name} must be positive")));
        }
    }
    if m.min_factor > m.max_factor {
        return Err(invalid(
            "modifiers.min_factor exceeds max_factor".to_string(),
        ));
    }
    if let Some(reading) = input.modifiers.flare {
        if reading.level > MAX_FLARE_LEVEL {
            return Err(invalid(
                "modifiers.flare.level is off the symptom scale".to_string(),
            ));
        }
        // Consistency only: settled means level zero, a flare
        // severity means a positive level. Where mild becomes
        // full is the adapter's judgement, not re-derived here.
        if (reading.severity == FlareSeverity::None) != (reading.level == 0) {
            return Err(invalid(
                "modifiers.flare severity disagrees with its level".to_string(),
            ));
        }
    }
    // Continuity (schema v14): cut-points ordered, multipliers
    // reductions only, and the calibration fact internally
    // consistent — status and factor re-derived from the supplied
    // gates, median and fixed multiplier, in the adapter's gating
    // order (insufficient, uncertain, disabled, report-only, then
    // relax-blocked / equals-fixed / applied). A fact that
    // disagrees with its own gates is malformed, never applied.
    validate_continuity_tiers(
        m.continuity_short_gap_days,
        m.continuity_medium_gap_days,
        m.continuity_long_gap_days,
        m.continuity_medium_multiplier,
        m.continuity_long_multiplier,
    )?;
    check_finite(
        "modifiers.continuity_anchor_max_excess",
        m.continuity_anchor_max_excess,
    )?;
    if m.continuity_anchor_max_excess < 0.0 {
        return Err(invalid(
            "modifiers.continuity_anchor_max_excess must not be negative".to_string(),
        ));
    }
    let calibration = &input.modifiers.continuity_calibration;
    check_finite("continuity_calibration.confidence", calibration.confidence)?;
    if calibration.confidence <= 0.0 || calibration.confidence >= 1.0 {
        return Err(invalid(
            "continuity_calibration.confidence must be within (0, 1)".to_string(),
        ));
    }
    check_finite(
        "continuity_calibration.max_ci_width",
        calibration.max_ci_width,
    )?;
    check_finite(
        "continuity_calibration.factor_floor",
        calibration.factor_floor,
    )?;
    if calibration.max_ci_width < 0.0
        || calibration.factor_floor < 0.0
        || calibration.factor_floor > 1.0
    {
        return Err(invalid(
            "continuity_calibration max_ci_width/factor_floor out of range".to_string(),
        ));
    }
    let band_n_total: u32 = calibration.bands.bands().iter().map(|(_, e)| e.n).sum();
    if band_n_total != calibration.n_total {
        return Err(invalid(
            "continuity_calibration.n_total disagrees with the band counts".to_string(),
        ));
    }
    for (band, estimate) in calibration.bands.bands() {
        let label = band.as_str();
        for (name, value) in [
            ("median", estimate.median),
            ("ci_low", estimate.ci_low),
            ("ci_high", estimate.ci_high),
            ("factor", estimate.factor),
        ] {
            if let Some(value) = value {
                check_finite(&format!("continuity_calibration.{label}.{name}"), value)?;
            }
        }
        if estimate.reason.is_empty() {
            return Err(invalid(format!(
                "continuity_calibration.{label}.reason must state why"
            )));
        }
        if let (Some(low), Some(high)) = (estimate.ci_low, estimate.ci_high) {
            if low > high {
                return Err(invalid(format!(
                    "continuity_calibration.{label} interval is inverted"
                )));
            }
        }
        let fixed = modifiers::fixed_factor(band, m);
        let expected = if estimate.n < calibration.min_returns_per_band
            || calibration.n_total < calibration.min_total_returns
        {
            ContinuityBandStatus::Insufficient
        } else if match (estimate.ci_low, estimate.ci_high) {
            (Some(low), Some(high)) => high - low > calibration.max_ci_width,
            _ => true,
        } {
            ContinuityBandStatus::Uncertain
        } else if !calibration.enabled {
            ContinuityBandStatus::Disabled
        } else if !calibration.apply {
            ContinuityBandStatus::ReportOnly
        } else {
            let Some(median) = estimate.median else {
                return Err(invalid(format!(
                    "continuity_calibration.{label} is gated ok without a median"
                )));
            };
            if !calibration.allow_relax_fixed && median > fixed {
                ContinuityBandStatus::RelaxBlocked
            } else {
                let candidate = if calibration.allow_relax_fixed {
                    median
                } else {
                    median.min(fixed)
                };
                let factor = candidate.clamp(calibration.factor_floor, 1.0);
                if (factor - fixed).abs() < 1e-9 {
                    ContinuityBandStatus::EqualsFixed
                } else {
                    ContinuityBandStatus::Applied
                }
            }
        };
        if estimate.status != expected {
            return Err(invalid(format!(
                "continuity_calibration.{label}.status disagrees with its gates"
            )));
        }
        match (expected, estimate.factor, estimate.median) {
            (ContinuityBandStatus::Applied, Some(factor), Some(median)) => {
                let candidate = if calibration.allow_relax_fixed {
                    median
                } else {
                    median.min(fixed)
                };
                let derived = candidate.clamp(calibration.factor_floor, 1.0);
                // The adapter rounds the applied factor to four
                // decimals (note contract); allow that rounding.
                if (factor - derived).abs() > 0.000_05 + evaluator::EPSILON
                    || factor <= 0.0
                    || factor > 1.0
                {
                    return Err(invalid(format!(
                        "continuity_calibration.{label}.factor disagrees with its median/gates"
                    )));
                }
            }
            (ContinuityBandStatus::Applied, _, _) => {
                return Err(invalid(format!(
                    "continuity_calibration.{label} applied without a factor"
                )));
            }
            (_, Some(_), _) => {
                return Err(invalid(format!(
                    "continuity_calibration.{label} carries a factor it did not apply"
                )));
            }
            _ => {}
        }
    }
    // Volume scales must carry their tolerance; other scales must
    // not invent one (schema v10 Option, no filler).
    for (name, scale) in [
        (
            "volume_usefulness",
            &input.settings.role_quality.volume_usefulness,
        ),
        (
            "productive_volume",
            &input.settings.role_quality.productive_volume,
        ),
    ] {
        match scale.tolerance {
            Some(tolerance) => {
                check_finite(&format!("role_quality.{name}.tolerance"), tolerance)?;
                if tolerance < 0.0 {
                    return Err(invalid(format!(
                        "role_quality.{name}.tolerance must not be negative"
                    )));
                }
            }
            None => {
                return Err(invalid(format!(
                    "role_quality.{name}.tolerance is required"
                )));
            }
        }
    }
    if let Some(facts) = &input.resolved_undulation {
        if facts.cycle_week == 0 || facts.plan.is_empty() {
            return Err(invalid(
                "undulation cycle_week/plan is malformed".to_string(),
            ));
        }
        let mut layers: Vec<&str> = Vec::new();
        for layer in &facts.plan {
            if layer.layer.is_empty()
                || layer.scheme_name.is_empty()
                || layers.contains(&layer.layer.as_str())
            {
                return Err(invalid("undulation plan layer is malformed".to_string()));
            }
            layers.push(&layer.layer);
        }
    }
    // Schema v8 facts: malformed back-flare/trim/stack facts are
    // invalid input, never a silently neutral reading.
    let floor = input.settings.modifiers.automatic_load_stack_floor;
    check_finite("modifiers.automatic_load_stack_floor", floor)?;
    if floor <= 0.0 || floor > 1.0 {
        return Err(invalid(
            "modifiers.automatic_load_stack_floor must be within (0, 1]".to_string(),
        ));
    }
    if let Some(flare) = &input.back_flare {
        if flare.level == 0 || flare.level > MAX_FLARE_LEVEL {
            return Err(invalid(
                "back_flare.level must be a positive symptom level".to_string(),
            ));
        }
        if flare.severity == FlareSeverity::None {
            return Err(invalid(
                "back_flare.severity must be mild or full".to_string(),
            ));
        }
        if let DoseCeiling::AddedKg { kg } = flare.erector_dose {
            check_finite("back_flare.erector_dose.kg", kg)?;
            if kg <= 0.0 {
                return Err(invalid(
                    "back_flare.erector_dose added kg must be positive;                      bodyweight is its own ceiling kind"
                        .to_string(),
                ));
            }
        }
    }
    let exposure = &input.trims.exposure;
    if exposure.signal == ExposureSignal::High && exposure.ratio.is_none() {
        return Err(invalid(
            "trims.exposure.ratio is required when signal is high".to_string(),
        ));
    }
    if let Some(ratio) = exposure.ratio {
        check_finite("trims.exposure.ratio", ratio)?;
    }
    let mut exposure_groups: Vec<&str> = Vec::new();
    for group in &exposure.groups {
        if group.group.is_empty() || exposure_groups.contains(&group.group.as_str()) {
            return Err(invalid(format!(
                "duplicate or empty trims.exposure group {:?}",
                group.group
            )));
        }
        exposure_groups.push(&group.group);
        check_finite("trims.exposure.baseline", group.baseline)?;
        if group.baseline < 0.0 {
            return Err(invalid(
                "trims.exposure.baseline must not be negative".to_string(),
            ));
        }
        if let Some(ratio) = group.ratio {
            check_finite("trims.exposure.group.ratio", ratio)?;
        }
    }
    let mut mrv_groups: Vec<&str> = Vec::new();
    for group in &input.trims.mrv.groups {
        if group.group.is_empty() || mrv_groups.contains(&group.group.as_str()) {
            return Err(invalid(format!(
                "duplicate or empty trims.mrv group {:?}",
                group.group
            )));
        }
        mrv_groups.push(&group.group);
    }
    let spinal_trim = &input.trims.spinal;
    if spinal_trim.week.is_empty()
        || spinal_trim.set_factors.is_empty()
        || spinal_trim.intensity_factors.is_empty()
    {
        return Err(invalid(
            "trims.spinal week/set_factors/intensity_factors must be supplied".to_string(),
        ));
    }
    check_finite("trims.spinal.cap", spinal_trim.cap)?;
    check_finite("trims.spinal.prior_cost", spinal_trim.prior_cost)?;
    if spinal_trim.cap < 0.0 || spinal_trim.prior_cost < 0.0 {
        return Err(invalid(
            "trims.spinal cap/prior_cost must not be negative".to_string(),
        ));
    }
    for band in spinal_trim
        .set_factors
        .iter()
        .chain(spinal_trim.intensity_factors.iter())
    {
        check_finite("trims.spinal.band.max", band.max)?;
        check_finite("trims.spinal.band.factor", band.factor)?;
        if band.factor < 0.0 {
            return Err(invalid(
                "trims.spinal band factor must not be negative".to_string(),
            ));
        }
    }
    // Schema v9 facts: malformed session-fit facts are invalid
    // input, never a silently neutral stage. YAML constants are
    // supplied in full; the core compiles in no policy number.
    let fit = &input.session_fit;
    check_finite(
        "session_fit.technique.load_multiplier",
        fit.technique.load_multiplier,
    )?;
    if fit.technique.load_multiplier <= 0.0 || fit.technique.load_multiplier > 1.0 {
        return Err(invalid(
            "session_fit.technique.load_multiplier must be within (0, 1]".to_string(),
        ));
    }
    // rir_floor/rir_cap are the YAML-supplied policy values
    // (technique-throttle.v1.yaml). No ceiling check belongs
    // here: both are `WorkingRir`, so a cap above the working
    // range — one that would let the throttle target a warm-up
    // (DEC-RIR-01) — cannot be stated in the document at all
    // and was rejected at deserialization. What remains is the
    // policy shape: a floor of at least 1, not above the cap.
    if fit.technique.rir_floor == crate::rir::WorkingRir::ZERO
        || fit.technique.rir_floor > fit.technique.rir_cap
    {
        return Err(invalid(
            "session_fit.technique rir_floor/rir_cap are malformed".to_string(),
        ));
    }
    match &fit.technique.patterns {
        None => {
            if !fit.technique.include_main || !fit.technique.pattern_note.is_null() {
                return Err(invalid(
                    "session_fit.technique default scope must include main work with a null pattern note"
                        .to_string(),
                ));
            }
        }
        Some(patterns) => {
            if patterns.is_empty()
                || patterns.iter().any(String::is_empty)
                || patterns.windows(2).any(|pair| pair[0] >= pair[1])
            {
                return Err(invalid(
                    "session_fit.technique.patterns must be non-empty, sorted and unique"
                        .to_string(),
                ));
            }
        }
    }
    let fit_cfg = &fit.config;
    if fit_cfg.targets_minutes.is_empty()
        || fit_cfg.targets_minutes.contains(&0)
        || !fit_cfg
            .targets_minutes
            .contains(&fit_cfg.default_target_minutes)
        || fit_cfg.accessory_floor_sets == 0
        || fit_cfg.main_lift_floor_sets == 0
        || fit_cfg.set_seconds == 0
        || fit_cfg.warmup_set_seconds == 0
        || fit_cfg.pattern_history_days == 0
        || fit_cfg.accessory_max_sets == 0
    {
        return Err(invalid("session_fit.config is malformed".to_string()));
    }
    if fit.minimum.requested {
        // Schema v24: an explicit accessory-only session is
        // shaped to its requested fill target, which may be the
        // profile maximum rather than a YAML minimum target, so
        // any positive target is accepted exactly in that typed
        // shape. A normal minimum target stays YAML-bound.
        let target_ok = match fit.minimum.target_minutes {
            Some(target) if fit.minimum.accessories_only => target > 0,
            Some(target) => fit_cfg.targets_minutes.contains(&target),
            None => false,
        };
        if !target_ok {
            return Err(invalid(
                "session_fit.minimum.target_minutes must be one of config.targets_minutes \
                 (any positive target for an explicit accessory-only session)"
                    .to_string(),
            ));
        }
    } else if fit.minimum.target_minutes.is_some() {
        return Err(invalid(
            "session_fit.minimum.target_minutes must be null when not requested".to_string(),
        ));
    }
    if fit.minimum.accessories_only {
        // The typed shape is a contract, checked from typed
        // facts only (never the session-type name): requested,
        // no deeper main tier, no essential/main slot, and no
        // required-pattern coverage contract to relax.
        if !fit.minimum.requested || fit.minimum.include_main {
            return Err(invalid(
                "session_fit.minimum.accessories_only requires a requested minimum \
                 without include_main"
                    .to_string(),
            ));
        }
        if input
            .slots
            .iter()
            .any(|slot| slot.essential || slot.role == Role::Main)
        {
            return Err(invalid(
                "an explicit accessory-only session must not carry essential or \
                 main-role slots"
                    .to_string(),
            ));
        }
        if !input.constraints.required_patterns.is_empty() {
            return Err(invalid(
                "an explicit accessory-only session must not carry required patterns".to_string(),
            ));
        }
        if input.slots.is_empty() {
            return Err(invalid(
                "an explicit accessory-only session must carry at least one slot".to_string(),
            ));
        }
    }
    if fit.time_fit.enabled && fit.time_fit.target_minutes == 0 {
        return Err(invalid(
            "session_fit.time_fit.target_minutes must be positive".to_string(),
        ));
    }
    let mut mix_ids: Vec<&str> = Vec::new();
    for entry in &input.trims.spinal.prior_mix {
        if entry.exercise_id.is_empty()
            || entry.exposures == 0
            || mix_ids.contains(&entry.exercise_id.as_str())
        {
            return Err(invalid("trims.spinal.prior_mix is malformed".to_string()));
        }
        mix_ids.push(&entry.exercise_id);
    }
    let under = &input.under_mev;
    if under.enabled && under.add_sets == 0 {
        return Err(invalid(
            "under_mev add_sets must be positive when enabled".to_string(),
        ));
    }
    let mut under_groups: Vec<&str> = Vec::new();
    for group in &under.groups {
        if group.group.is_empty() || under_groups.contains(&group.group.as_str()) {
            return Err(invalid(format!(
                "duplicate or empty under_mev group {:?}",
                group.group
            )));
        }
        under_groups.push(&group.group);
        check_finite("under_mev.mev", group.mev)?;
        check_finite("under_mev.average_sets", group.average_sets)?;
        if group.mev < 0.0 || group.average_sets < 0.0 {
            return Err(invalid(format!(
                "under_mev group {} has negative mev/average",
                group.group
            )));
        }
    }
    Ok(())
}

/// Winner work row while session fit runs (schema v9).
struct WinnerWork {
    position: usize,
    slot: crate::input::SlotInput,
    solved: loads::SolvedLoad,
    warmups: Vec<crate::output::WarmupSet>,
}

fn validate(input: &ResolverInput) -> Result<(), ResolveError> {
    let slot_ids = validate_slots(input)?;
    validate_groups(input, &slot_ids)?;
    validate_constraints(input)
}

/// Eligibility then dwell per slot, template order. Exclusions merge
/// in canonical exercise-id order within each slot (input pool order
/// never decides diagnostics order). Returns the session seed,
/// dwell-ordered pools, exclusions, dwell diagnostics and warnings.
type EligibilityAndDwell = (
    u64,
    Vec<Vec<usize>>,
    Vec<Exclusion>,
    Vec<DwellOrdering>,
    Vec<Warning>,
);

fn eligibility_and_dwell(input: &ResolverInput) -> EligibilityAndDwell {
    let base_seed = input.settings.dwell.seed.unwrap_or_else(dwell::free_seed);
    let mut ordered: Vec<Vec<usize>> = Vec::with_capacity(input.slots.len());
    let mut exclusions: Vec<Exclusion> = Vec::new();
    let mut dwell_ordering = Vec::with_capacity(input.slots.len());
    let mut warnings: Vec<Warning> = Vec::new();
    for slot in &input.slots {
        let eligible = eligibility::eligible_candidates(slot, input.settings.eligibility);
        let dwell = dwell::order_slot(slot, &eligible.eligible, &input.settings.dwell, base_seed);
        let mut slot_exclusions = eligible.exclusions;
        slot_exclusions.extend(dwell.exclusions);
        slot_exclusions.sort_by(|a, b| a.exercise_id.cmp(&b.exercise_id));
        exclusions.extend(slot_exclusions);
        if let Some(warning) = dwell.warning {
            warnings.push(warning);
        }
        dwell_ordering.push(dwell.ordering);
        ordered.push(dwell.ordered);
    }

    (base_seed, ordered, exclusions, dwell_ordering, warnings)
}

/// Accessory-only rescue plan (schema v15, issue #105): decided
/// from the empty-pool shape before search, filled after the
/// winner is known. `target_minutes` is the effective fill
/// target — the YAML rescue target shortened by a requested
/// minimum or the required time target when either is smaller,
/// so the rescue never fills past a length the athlete asked for.
struct AccessoryPlan {
    main_unit_id: String,
    omitted_essential: Vec<usize>,
    target_minutes: u32,
}

impl AccessoryPlan {
    fn outcome(&self, input: &ResolverInput, status: AccessoryOnlyStatus) -> AccessoryOnlyOutcome {
        AccessoryOnlyOutcome {
            applied: status != AccessoryOnlyStatus::NotApplied,
            status,
            main_slot_id: Some(self.main_unit_id.clone()),
            omitted_essential_slot_ids: self
                .omitted_essential
                .iter()
                .map(|&index| input.slots[index].id.clone())
                .collect(),
            target_minutes: self.target_minutes,
            before_minutes: 0.0,
            after_minutes: 0.0,
            added_sets: 0,
            capped_sets: 0,
            filled: Vec::new(),
        }
    }
}

fn accessory_target_minutes(input: &ResolverInput) -> u32 {
    // No separate fallback length: requested minimum target, else
    // the smallest minimum-session YAML target (a rescue is the
    // minimum viable session), capped by time fit.
    let fit = &input.session_fit;
    let mut target = fit
        .config
        .targets_minutes
        .iter()
        .min()
        .copied()
        .unwrap_or(fit.config.default_target_minutes);
    if fit.minimum.requested {
        if let Some(minimum) = fit.minimum.target_minutes {
            target = minimum;
        }
    }
    if fit.time_fit.enabled {
        target = target.min(fit.time_fit.target_minutes);
    }
    target
}

/// Apply the empty-pool rules. A main-role empty unit triggers
/// the accessory-only rescue when enabled: every essential slot
/// is omitted (the session is genuinely accessory-only, not a
/// main-less session still carrying essential support work) and
/// the remaining units search as usual. With the rescue disabled
/// a main-role empty unit is typed infeasibility (returned as
/// `Err` output, not an error). Any other empty unit is omitted
/// with a warning, essential flag or not — essential marks
/// non-negotiable structure when candidates exist, it does not
/// hold the session hostage when injury/veto empties a support
/// pool. Returns searchable units, omitted slot indices and the
/// rescue plan when triggered.
type SearchableUnits = (Vec<search::Unit>, Vec<usize>, Option<AccessoryPlan>);

#[allow(clippy::too_many_lines)]
fn searchable_units(
    input: &ResolverInput,
    units: &[search::Unit],
    exclusions: &[Exclusion],
    dwell_ordering: &[DwellOrdering],
    warnings: &mut Vec<Warning>,
) -> Result<SearchableUnits, Box<ResolverOutput>> {
    let unit_is_group = |unit: &search::Unit| {
        unit.slot_indices.len() > 1
            || input
                .choose_one_groups
                .iter()
                .any(|group| group.id == unit.id)
    };
    let unit_has_main = |unit: &search::Unit| {
        unit.slot_indices
            .iter()
            .any(|&index| input.slots[index].role == Role::Main)
    };
    let plan = if input.session_fit.accessory_fallback_enabled {
        units
            .iter()
            .find(|unit| unit.options.is_empty() && unit_has_main(unit))
            .map(|unit| AccessoryPlan {
                main_unit_id: unit.id.clone(),
                omitted_essential: input
                    .slots
                    .iter()
                    .enumerate()
                    .filter(|(_, slot)| slot.essential)
                    .map(|(index, _)| index)
                    .collect(),
                target_minutes: accessory_target_minutes(input),
            })
    } else {
        None
    };
    if let Some(plan) = &plan {
        let omitted_ids: Vec<&str> = plan
            .omitted_essential
            .iter()
            .map(|&index| input.slots[index].id.as_str())
            .collect();
        warnings.push(Warning {
            code: "accessory_only_fallback".to_string(),
            message: format!(
                "accessory-only session: no eligible main lift for the requested {} session; \
                 essential slot(s) {} omitted, accessory sets fill toward {} minutes within caps",
                input.session.session_type,
                omitted_ids.join(", "),
                plan.target_minutes
            ),
            slot_id: units
                .iter()
                .find(|unit| unit.id == plan.main_unit_id)
                .filter(|unit| !unit_is_group(unit))
                .map(|unit| unit.id.clone()),
        });
    }
    let mut searchable: Vec<search::Unit> = Vec::new();
    let mut omitted: Vec<usize> = Vec::new();
    for unit in units {
        if plan.is_some() {
            // Rescue: no essential slot is emitted. A choose-one
            // group keeps its non-essential alternatives.
            let kept_options: Vec<search::Choice> = unit
                .options
                .iter()
                .filter(|choice| !input.slots[choice.slot_index].essential)
                .copied()
                .collect();
            if !kept_options.is_empty() {
                // Every essential slot is omitted by the rescue, even
                // when a choose-one unit keeps a non-essential
                // alternative; required-pattern relaxation must count
                // the filtered essential slots as omitted too.
                omitted.extend(
                    unit.slot_indices
                        .iter()
                        .copied()
                        .filter(|&index| input.slots[index].essential),
                );
                let mut kept = unit.clone();
                kept.options = kept_options;
                searchable.push(kept);
                continue;
            }
            omitted.extend(unit.slot_indices.iter().copied());
            if unit.options.is_empty()
                && !unit
                    .slot_indices
                    .iter()
                    .any(|&index| input.slots[index].essential)
            {
                warnings.push(Warning {
                    code: if unit_is_group(unit) {
                        "choose_one_group_skipped_no_eligible_candidate".to_string()
                    } else {
                        "slot_skipped_no_eligible_candidate".to_string()
                    },
                    message: format!(
                        "{} {} omitted: no eligible candidate (modified session)",
                        if unit_is_group(unit) {
                            "choose-one group"
                        } else {
                            "slot"
                        },
                        unit.id
                    ),
                    slot_id: if unit_is_group(unit) {
                        None
                    } else {
                        Some(unit.id.clone())
                    },
                });
            }
            continue;
        }
        if !unit.options.is_empty() {
            searchable.push(unit.clone());
            continue;
        }
        let is_group = unit_is_group(unit);
        if unit_has_main(unit) {
            let (constraint, slot_id, detail) = if is_group {
                (
                    InfeasibleConstraint::ChooseOneUnsatisfiable,
                    None,
                    format!(
                        "choose-one group {} has no eligible candidate in any alternative ({})",
                        unit.id,
                        unit.slot_indices
                            .iter()
                            .map(|&index| input.slots[index].id.as_str())
                            .collect::<Vec<_>>()
                            .join(", ")
                    ),
                )
            } else {
                (
                    InfeasibleConstraint::NoEligibleCandidate,
                    Some(unit.id.clone()),
                    format!("main slot {} has no eligible candidate", unit.id),
                )
            };
            return Err(Box::new(infeasible_output(
                input,
                constraint,
                slot_id,
                detail,
                exclusions,
                dwell_ordering,
                warnings.clone(),
                AccessoryOnlyOutcome::default(),
            )));
        }
        omitted.extend(unit.slot_indices.iter().copied());
        warnings.push(Warning {
            code: if is_group {
                "choose_one_group_skipped_no_eligible_candidate".to_string()
            } else {
                "slot_skipped_no_eligible_candidate".to_string()
            },
            message: format!(
                "{} {} omitted: no eligible candidate (modified session)",
                if is_group { "choose-one group" } else { "slot" },
                unit.id
            ),
            slot_id: if is_group {
                None
            } else {
                Some(unit.id.clone())
            },
        });
    }
    if input.session_fit.minimum.accessories_only && searchable.is_empty() {
        // Explicit accessory-only shape (schema v24): every
        // shaped slot's pool was emptied (injury/veto/policy).
        // An empty session is never a prescription; fail typed
        // and explicit instead of resolving zero items.
        return Err(Box::new(infeasible_output(
            input,
            InfeasibleConstraint::NoEligibleCandidate,
            None,
            "explicit accessory-only session infeasible: no eligible accessory \
             candidate remains in any shaped slot"
                .to_string(),
            exclusions,
            dwell_ordering,
            warnings.clone(),
            AccessoryOnlyOutcome::default(),
        )));
    }
    if let Some(plan) = &plan {
        if searchable.is_empty() {
            // Fail clearly: the rescue was attempted and even the
            // accessory session has nothing eligible to prescribe.
            let omitted_ids: Vec<&str> = plan
                .omitted_essential
                .iter()
                .map(|&index| input.slots[index].id.as_str())
                .collect();
            return Err(Box::new(infeasible_output(
                input,
                InfeasibleConstraint::NoEligibleCandidate,
                Some(plan.main_unit_id.clone()),
                format!(
                    "accessory-only rescue attempted and infeasible: no eligible main lift, \
                     and no eligible accessory candidate remains after omitting essential \
                     slot(s) {}",
                    omitted_ids.join(", ")
                ),
                exclusions,
                dwell_ordering,
                warnings.clone(),
                plan.outcome(input, AccessoryOnlyStatus::Infeasible),
            )));
        }
    }
    Ok((searchable, omitted, plan))
}

/// Whether every required pattern matches a distinct searchable unit option.
///
/// This is the same maximum-matching rule the search pruning and the
/// infeasibility classifier use, so relaxation keeps exactly the patterns a
/// complete assignment could still cover.
fn required_patterns_matchable(
    patterns: &[String],
    searchable: &[search::Unit],
    input: &ResolverInput,
) -> bool {
    let adjacency: Vec<Vec<usize>> = patterns
        .iter()
        .map(|pattern| {
            searchable
                .iter()
                .enumerate()
                .filter(|(_, unit)| {
                    unit.options.iter().any(|option| {
                        evaluator::covers(
                            &input.slots[option.slot_index].candidates[option.candidate_index],
                            pattern,
                        )
                    })
                })
                .map(|(index, _)| index)
                .collect()
        })
        .collect();
    let matched = evaluator::max_matching(&adjacency, searchable.len());
    matched.iter().all(Option::is_some)
}

/// Typed infeasibility before search (empty main pool, or an
/// accessory rescue with nothing left to prescribe).
#[allow(clippy::too_many_arguments)]
fn infeasible_output(
    input: &ResolverInput,
    constraint: InfeasibleConstraint,
    slot_id: Option<String>,
    detail: String,
    exclusions: &[Exclusion],
    dwell_ordering: &[DwellOrdering],
    warnings: Vec<Warning>,
    accessory_only: AccessoryOnlyOutcome,
) -> ResolverOutput {
    ResolverOutput::Infeasible {
        schema_version: SUPPORTED_SCHEMA_VERSION,
        infeasibility: Infeasibility {
            constraint,
            slot_id,
            detail,
        },
        diagnostics: Diagnostics {
            exclusions: exclusions.to_vec(),
            dwell_ordering: dwell_ordering.to_vec(),
            search: SearchStats {
                nodes_visited: 0,
                assignments_evaluated: 0,
                node_budget: input.settings.node_budget,
                budget_bound: false,
                exhaustive: false,
                pruned_spinal: 0,
                pruned_required_pattern: 0,
                pruned_bound: 0,
            },
            quality_key: None,
            search_order: Vec::new(),
            undulation: None,
            under_mev: crate::output::UnderMevOutcome::default(),
            deload: None,
            deload_suggestion: None,
            deload_evaluation: input
                .deload
                .derived
                .as_ref()
                .map(|derived| derived.evaluation.clone()),
            load_adjustment: crate::output::LoadAdjustmentOutcome::default(),
            back_flare: None,
            load_stack: crate::output::LoadStackOutcome {
                floor: input.settings.modifiers.automatic_load_stack_floor,
                capped: Vec::new(),
            },
            trims: None,
            spinal_week: None,
            technique: None,
            minimum: None,
            time_fit: None,
            continuity: programme::continuity_outcome(input, &[], &[]).0,
            accessory_only,
            accessory_shape: None,
            limitations: Vec::new(),
        },
        warnings,
    }
}

/// Accessory-only fill (schema v15): cap every winning slot at
/// the YAML per-slot accessory cap, then add sets round-robin in
/// template order to accessory-role slots only — power/quality
/// work is never padded to fill the clock — while the estimate
/// stays under the target and every cap holds: per-slot cap,
/// weekly volume band high per group and in total, MRV landmark
/// cap, and the scaled spinal cap. Deterministic; the checker
/// re-derives it exactly. Returns pre-reduction sets, fill and
/// capped sets per choice position, and the outcome.
#[allow(clippy::too_many_lines)]
fn accessory_fill(
    input: &ResolverInput,
    plan: &AccessoryPlan,
    choices: &[search::Choice],
    under_mev_added: &[u32],
) -> (Vec<u32>, Vec<u32>, Vec<u32>, AccessoryOnlyOutcome) {
    let cfg = &input.session_fit.config;
    let cap = cfg.accessory_max_sets;
    let mut sets: Vec<u32> = choices
        .iter()
        .enumerate()
        .map(|(position, choice)| {
            input.slots[choice.slot_index].scheme.sets
                + under_mev_added.get(position).copied().unwrap_or(0)
        })
        .collect();
    let mut capped: Vec<u32> = vec![0; choices.len()];
    for (position, value) in sets.iter_mut().enumerate() {
        if *value > cap {
            capped[position] = *value - cap;
            *value = cap;
        }
    }
    let estimate = |sets: &[u32]| -> f64 {
        let total: f64 = choices
            .iter()
            .zip(sets)
            .map(|(choice, count)| {
                let rest = input.slots[choice.slot_index]
                    .scheme
                    .rest_seconds
                    .unwrap_or(0);
                f64::from(*count) * (f64::from(cfg.set_seconds) + f64::from(rest))
            })
            .sum();
        session_fit::round1(total / 60.0)
    };
    let before = estimate(&sets);
    let group_session_sets = |sets: &[u32], group: &str| -> f64 {
        choices
            .iter()
            .zip(sets)
            .filter(|(choice, _)| {
                input.slots[choice.slot_index].candidates[choice.candidate_index]
                    .volume_target_key
                    .as_deref()
                    == Some(group)
            })
            .map(|(_, count)| f64::from(*count))
            .sum()
    };
    let spinal_ok = |sets: &[u32]| -> bool {
        let slots: Vec<crate::input::SlotInput> = choices
            .iter()
            .zip(sets)
            .map(|(choice, count)| {
                let mut slot = input.slots[choice.slot_index].clone();
                slot.scheme.sets = *count;
                slot
            })
            .collect();
        let chosen: Vec<Chosen<'_>> = choices
            .iter()
            .zip(&slots)
            .map(|(choice, slot)| Chosen {
                slot,
                candidate: &input.slots[choice.slot_index].candidates[choice.candidate_index],
                rank: choice.rank,
            })
            .collect();
        evaluator::spinal_total(input, &chosen)
            .is_ok_and(|total| total <= input.constraints.spinal.cap + evaluator::EPSILON)
    };
    let mut fill: Vec<u32> = vec![0; choices.len()];
    loop {
        if estimate(&sets) >= f64::from(plan.target_minutes) {
            break;
        }
        let mut progressed = false;
        for position in 0..choices.len() {
            if estimate(&sets) >= f64::from(plan.target_minutes) {
                break;
            }
            let choice = &choices[position];
            let slot = &input.slots[choice.slot_index];
            let candidate = &slot.candidates[choice.candidate_index];
            // Accessory-role, non-power work only: quality work
            // and support structure are never padded for time.
            if slot.role != Role::Accessory || slot.scheme.power || sets[position] >= cap {
                continue;
            }
            let mut trial = sets.clone();
            trial[position] += 1;
            if estimate(&trial) > f64::from(plan.target_minutes) {
                continue;
            }
            if let Some(key) = &candidate.volume_target_key {
                if let Some(group) = input
                    .constraints
                    .volume
                    .groups
                    .iter()
                    .find(|group| &group.group == key)
                {
                    let band_high = group.target_sets
                        + input
                            .constraints
                            .volume
                            .band_min_sets
                            .max(input.constraints.volume.tolerance * group.target_sets);
                    if group.done_sets + group_session_sets(&trial, key)
                        > band_high + evaluator::EPSILON
                    {
                        continue;
                    }
                }
                if input.trims.mrv.enabled {
                    if let Some(fact) = input.trims.mrv.groups.iter().find(|g| &g.group == key) {
                        if f64::from(fact.prior_sets) + group_session_sets(&trial, key)
                            > f64::from(fact.mrv) + evaluator::EPSILON
                        {
                            continue;
                        }
                    }
                }
            }
            if !input.constraints.volume.groups.is_empty() {
                let total_done: f64 = input
                    .constraints
                    .volume
                    .groups
                    .iter()
                    .map(|group| group.done_sets)
                    .sum();
                let total_session: f64 = input
                    .constraints
                    .volume
                    .groups
                    .iter()
                    .map(|group| group_session_sets(&trial, &group.group))
                    .sum();
                if total_done + total_session
                    > input.constraints.volume.band_high_total_sets + evaluator::EPSILON
                {
                    continue;
                }
            }
            if !spinal_ok(&trial) {
                continue;
            }
            sets = trial;
            fill[position] += 1;
            progressed = true;
        }
        if !progressed {
            break;
        }
    }
    let after = estimate(&sets);
    let mut outcome = plan.outcome(
        input,
        if after >= f64::from(plan.target_minutes) {
            AccessoryOnlyStatus::Applied
        } else {
            AccessoryOnlyStatus::Partial
        },
    );
    outcome.before_minutes = before;
    outcome.after_minutes = after;
    outcome.added_sets = fill.iter().sum();
    outcome.capped_sets = capped.iter().sum();
    outcome.filled = choices
        .iter()
        .zip(&fill)
        .filter(|(_, added)| **added > 0)
        .map(|(choice, added)| AccessoryFillEntry {
            slot_id: input.slots[choice.slot_index].id.clone(),
            added_sets: *added,
        })
        .collect();
    (sets, fill, capped, outcome)
}

/// Classify why no feasible assignment exists: budget, required
/// coverage (ignoring spinal), or the spinal cap.
fn classify_infeasibility(
    input: &ResolverInput,
    searchable: &[search::Unit],
    stats: SearchStats,
    warnings: &mut Vec<Warning>,
) -> (InfeasibleConstraint, String) {
    let (constraint, detail) = if stats.budget_bound {
        warnings.push(Warning {
            code: "search_budget_bound".to_string(),
            message: format!(
                "node budget {} bound the search before any complete assignment",
                stats.node_budget
            ),
            slot_id: None,
        });
        (
            InfeasibleConstraint::SearchBudgetExhausted,
            format!(
                "node budget {} exhausted with no complete feasible assignment reached",
                stats.node_budget
            ),
        )
    } else {
        // Required coverage ignoring spinal: if even the
        // option sets cannot match required patterns to
        // distinct units, that is the binding constraint.
        let required = &input.constraints.required_patterns;
        let adjacency: Vec<Vec<usize>> = required
            .iter()
            .map(|pattern| {
                searchable
                    .iter()
                    .enumerate()
                    .filter(|(_, unit)| {
                        unit.options.iter().any(|choice| {
                            evaluator::covers(
                                &input.slots[choice.slot_index].candidates[choice.candidate_index],
                                pattern,
                            )
                        })
                    })
                    .map(|(index, _)| index)
                    .collect()
            })
            .collect();
        let matched = evaluator::max_matching(&adjacency, searchable.len());
        let uncovered: Vec<&str> = required
            .iter()
            .zip(&matched)
            .filter(|(_, unit)| unit.is_none())
            .map(|(pattern, _)| pattern.as_str())
            .collect();
        if uncovered.is_empty() {
            (
                InfeasibleConstraint::SpinalCap,
                format!(
                    "no assignment fits the weekly spinal cap {:.3} with {:.3} already spent (scaled units; {} partial assignments pruned on spinal)",
                    input.constraints.spinal.cap,
                    input.constraints.spinal.spent,
                    stats.pruned_spinal
                ),
            )
        } else {
            (
                InfeasibleConstraint::RequiredPatternUncovered,
                format!(
                    "required patterns cannot be covered by distinct slots: {}",
                    uncovered.join(", ")
                ),
            )
        }
    };
    (constraint, detail)
}

/// Re-evaluate the search winner in full for its breakdown,
/// warnings and ledger. Search compared allocation-light key cores;
/// the full evaluator derives its key from the same core, so this
/// cannot disagree with the search ordering. An `Err` would mean
/// search and evaluator diverged on hard feasibility; it is surfaced
/// as typed infeasibility rather than panicking.
fn evaluate_best(
    input: &ResolverInput,
    best: Option<&(Vec<search::Choice>, evaluator::KeyCore)>,
    seed: u64,
) -> Option<Result<evaluator::Evaluation, Infeasibility>> {
    best.map(|(choices, _core)| {
        let chosen: Vec<Chosen<'_>> = choices
            .iter()
            .map(|choice| Chosen {
                slot: &input.slots[choice.slot_index],
                candidate: &input.slots[choice.slot_index].candidates[choice.candidate_index],
                rank: choice.rank,
            })
            .collect();
        evaluator::evaluate(input, &chosen, seed)
    })
}

/// Classify one winner's load for the session-fit stages from
/// the core-known load: the dose ceiling when it governs, else
/// the solved load (e1RM-solved or the validated supplied base
/// scaled by the modifier ratio — both core-decided since schema
/// v15). Unknown loads carry the fact's typed reason in the
/// wording the minimum gate's issue list states.
fn classify_fit_load(
    input: &ResolverInput,
    candidate: &crate::input::Candidate,
    reduced: &programme::ReducedSlot,
    solved: &loads::SolvedLoad,
) -> (session_fit::FitLoad, Option<f64>) {
    use crate::input::LoadUnknownReason;
    use session_fit::FitLoad;
    let exercise_id = &candidate.exercise_id;
    if let Some(dose) = reduced.dose {
        return match dose {
            DoseCeiling::AddedKg { kg } => (FitLoad::Positive(Some(kg)), Some(kg)),
            DoseCeiling::Bodyweight => (FitLoad::BodyweightTotalZero, Some(0.0)),
        };
    }
    match solved.load_kg {
        Some(load) if load > 0.0 => (FitLoad::Positive(Some(load)), Some(load)),
        Some(_) if candidate.bodyweight => (FitLoad::BodyweightTotalZero, Some(0.0)),
        Some(_) => (FitLoad::Zero, Some(0.0)),
        None => {
            let reason = match candidate.load_fact.unknown_reason {
                Some(LoadUnknownReason::PowerQualityStopNoLoadTarget) => {
                    format!("{exercise_id}: power work is bodyweight/implement-only")
                }
                Some(LoadUnknownReason::BodyweightSourceMismatch) => format!(
                    "{exercise_id}: bodyweight load_source on a non-bodyweight exercise"
                ),
                Some(LoadUnknownReason::NoWorkingHistory) => {
                    format!("no working history for {exercise_id}")
                }
                _ => format!(
                    "no usable e1RM for {exercise_id} in the last {} days, and no earlier working load",
                    input.session_fit.e1rm_window_days
                ),
            };
            (FitLoad::Unknown(reason), None)
        }
    }
}

/// Resolve one session document (schema version already checked by
/// the caller, re-checked here for hand-built documents).
///
/// # Errors
/// [`ResolveError::UnsupportedSchemaVersion`] for an unknown version,
/// [`ResolveError::InvalidInput`] for a structurally malformed
/// document. Hard-constraint failure is *not* an error: it is the
/// `infeasible` output variant.
#[allow(clippy::too_many_lines)]
pub fn resolve_document(input: &ResolverInput) -> Result<ResolverOutput, ResolveError> {
    if input.schema_version != SUPPORTED_SCHEMA_VERSION {
        return Err(ResolveError::UnsupportedSchemaVersion {
            found: serde_json::json!(input.schema_version),
            supported: vec![SUPPORTED_SCHEMA_VERSION],
        });
    }
    validate(input)?;

    let (seed, ordered, exclusions, dwell_ordering, mut warnings) = eligibility_and_dwell(input);

    let units = search::build_units(input, &ordered, seed);
    let (searchable, omitted, accessory_plan) =
        match searchable_units(input, &units, &exclusions, &dwell_ordering, &mut warnings) {
            Ok(pair) => pair,
            Err(output) => return Ok(*output),
        };
    // Relax required patterns the eligible pools cannot cover
    // (injury-modified session): keep as many occurrences as the
    // searchable units can cover with distinct slots. A pattern the
    // template cannot structurally cover at all is not excused, so a
    // broken policy fails instead of silently dropping a requirement.
    let mut effective_owned: Option<ResolverInput> = None;
    let mut omitted_required_patterns: Vec<String> = Vec::new();
    if !input.constraints.required_patterns.is_empty() {
        let mut kept: Vec<String> = Vec::new();
        let mut matchable: Vec<String> = Vec::new();
        let mut relaxed_omitted: Vec<String> = Vec::new();
        let mut relaxed_unavailable: Vec<String> = Vec::new();
        for pattern in &input.constraints.required_patterns {
            // Coverage is the evaluator's `covers` everywhere (search,
            // relaxation, checker): required keys are materialised
            // volume-target keys, so a mapped pattern
            // (squat_unilateral -> squat, hamstring_eccentric ->
            // knee_flexion, power_throw -> power_jump) covers its key.
            let structurally_coverable = input.slots.iter().any(|slot| {
                slot.candidates
                    .iter()
                    .any(|candidate| evaluator::covers(candidate, pattern))
            });
            if !structurally_coverable {
                kept.push(pattern.clone());
                continue;
            }
            // Keep the pattern only when the surviving eligible units can
            // still match every kept requirement to a distinct unit; a
            // conflicting later pattern is the one relaxed, in policy order.
            let mut trial = matchable.clone();
            trial.push(pattern.clone());
            if required_patterns_matchable(&trial, &searchable, input) {
                matchable.push(pattern.clone());
                kept.push(pattern.clone());
                continue;
            }
            omitted_required_patterns.push(pattern.clone());
            let searchable_covers = searchable.iter().any(|unit| {
                unit.options.iter().any(|option| {
                    evaluator::covers(
                        &input.slots[option.slot_index].candidates[option.candidate_index],
                        pattern,
                    )
                })
            });
            let omitted_covers = omitted.iter().any(|&index| {
                input.slots[index]
                    .candidates
                    .iter()
                    .any(|candidate| evaluator::covers(candidate, pattern))
            });
            if !searchable_covers && omitted_covers {
                relaxed_omitted.push(pattern.clone());
            } else {
                relaxed_unavailable.push(pattern.clone());
            }
        }
        if !omitted_required_patterns.is_empty() {
            if !relaxed_omitted.is_empty() {
                relaxed_omitted.sort();
                relaxed_omitted.dedup();
                warnings.push(Warning {
                    code: "required_patterns_relaxed_omitted_slots".to_string(),
                    message: format!(
                        "required pattern(s) {} relaxed: only omitted slot(s) could cover them",
                        relaxed_omitted.join(", ")
                    ),
                    slot_id: None,
                });
            }
            if !relaxed_unavailable.is_empty() {
                relaxed_unavailable.sort();
                relaxed_unavailable.dedup();
                warnings.push(Warning {
                    code: "required_patterns_relaxed_unavailable".to_string(),
                    message: format!(
                        "required pattern(s) {} relaxed: the remaining eligible slots cannot cover them",
                        relaxed_unavailable.join(", ")
                    ),
                    slot_id: None,
                });
            }
            let mut owned = input.clone();
            owned.constraints.required_patterns = kept;
            effective_owned = Some(owned);
        }
    }
    let input: &ResolverInput = effective_owned.as_ref().unwrap_or(input);

    let result = search::search(input, &searchable, seed);
    let diagnostics_base = |quality_key,
                            limitations,
                            undulation,
                            under_mev,
                            deload,
                            deload_suggestion,
                            load_adjustment,
                            back_flare,
                            load_stack,
                            trims,
                            spinal_week,
                            technique,
                            minimum,
                            time_fit,
                            continuity,
                            accessory_only| Diagnostics {
        exclusions: exclusions.clone(),
        dwell_ordering: dwell_ordering.clone(),
        search: result.stats,
        quality_key,
        search_order: result.order.clone(),
        undulation,
        under_mev,
        deload,
        deload_suggestion,
        deload_evaluation: input
            .deload
            .derived
            .as_ref()
            .map(|derived| derived.evaluation.clone()),
        load_adjustment,
        back_flare,
        load_stack,
        trims,
        spinal_week,
        technique,
        minimum,
        time_fit,
        continuity,
        accessory_only,
        accessory_shape: None,
        limitations,
    };

    let best_evaluation = evaluate_best(input, result.best.as_ref(), seed);
    if let Some(Err(infeasibility)) = best_evaluation {
        return Ok(ResolverOutput::Infeasible {
            schema_version: SUPPORTED_SCHEMA_VERSION,
            infeasibility,
            diagnostics: diagnostics_base(
                None,
                Vec::new(),
                None,
                crate::output::UnderMevOutcome::default(),
                None,
                None,
                crate::output::LoadAdjustmentOutcome::default(),
                None,
                crate::output::LoadStackOutcome {
                    floor: input.settings.modifiers.automatic_load_stack_floor,
                    capped: Vec::new(),
                },
                None,
                None,
                None,
                None,
                None,
                programme::continuity_outcome(input, &[], &[]).0,
                accessory_plan
                    .as_ref()
                    .map_or_else(AccessoryOnlyOutcome::default, |plan| {
                        plan.outcome(input, AccessoryOnlyStatus::Infeasible)
                    }),
            ),
            warnings,
        });
    }
    if let (Some((choices, _core)), Some(Ok(evaluation))) = (result.best, best_evaluation) {
        if result.stats.budget_bound {
            warnings.push(Warning {
                    code: "search_budget_bound".to_string(),
                    message: format!(
                        "node budget {} bound the search; assignment is best-so-far, not proven optimal",
                        result.stats.node_budget
                    ),
                    slot_id: None,
                });
        }
        warnings.extend(evaluation.warnings.iter().cloned());

        // Programme shaping (issue #96): DUP final schemes and the
        // under-MEV outcome for the winner. Warnings carry the
        // documented warning wording; neither counts in the quality
        // key (see programme module docs).
        let chosen: Vec<Chosen<'_>> = choices
            .iter()
            .map(|choice| Chosen {
                slot: &input.slots[choice.slot_index],
                candidate: &input.slots[choice.slot_index].candidates[choice.candidate_index],
                rank: choice.rank,
            })
            .collect();
        let (undulation_outcome, dup_warnings) = programme::undulation_outcome(input, &chosen);
        warnings.extend(dup_warnings);
        warnings.extend(programme::under_mev_warnings(&evaluation.under_mev));

        // Winner only: flare/continuity modifiers, then the
        // injury/per-lift/deload reduction arithmetic (schema v7),
        // back-flare hold/dose and the load-stack cap (schema v8),
        // then the exposure/MRV/spinal trims, and only then top-set
        // structure, load solving at the final RIR and warm-ups
        // from the heaviest final load — structure and ramps see
        // the session actually prescribed, never a pre-trim shape
        // a later reducer would have to reconcile. Selection above
        // saw the pre-reduction programme, reductions run after selection.
        // Accessory-only fill/cap (schema v15): decided on the
        // winner before reductions, so every later stage sees
        // the rescued session's real set counts.
        let (accessory_sets, accessory_fill_sets, accessory_capped_sets, accessory_outcome) =
            match &accessory_plan {
                Some(plan) => {
                    let (sets, fill, capped, outcome) =
                        accessory_fill(input, plan, &choices, &evaluation.under_mev_added);
                    (Some(sets), fill, capped, outcome)
                }
                // Explicit accessory-only session: the same fill toward
                // the requested target (issue #157 B1). Not the rescue,
                // so the rescue outcome stays unapplied.
                None if input.session_fit.minimum.accessories_only => {
                    let explicit = AccessoryPlan {
                        main_unit_id: String::new(),
                        omitted_essential: Vec::new(),
                        target_minutes: input.session_fit.minimum.target_minutes.unwrap_or(0),
                    };
                    let (sets, fill, capped, _) =
                        accessory_fill(input, &explicit, &choices, &evaluation.under_mev_added);
                    (Some(sets), fill, capped, AccessoryOnlyOutcome::default())
                }
                None => (
                    None,
                    vec![0; choices.len()],
                    vec![0; choices.len()],
                    AccessoryOnlyOutcome::default(),
                ),
            };
        let mut load_limitations: Vec<String> = Vec::new();
        let mut reduced_slots: Vec<programme::ReducedSlot> = Vec::new();
        let mut effective_slots: Vec<crate::input::SlotInput> = Vec::new();
        let mut load_adjustment_outcome = crate::output::LoadAdjustmentOutcome::default();
        for (position, choice) in choices.iter().enumerate() {
            let slot = &input.slots[choice.slot_index];
            let candidate = &slot.candidates[choice.candidate_index];
            // Effective slot: DUP final reps and under-MEV final
            // sets, so reduction arithmetic, load solving, top-set
            // structure and warm-ups all see the prescribed scheme
            // before the deload set reduction (issue #96).
            let (reps_low, reps_high) = programme::final_reps(slot, candidate);
            let added = evaluation
                .under_mev_added
                .get(position)
                .copied()
                .unwrap_or(0);
            let mut effective_slot = slot.clone();
            effective_slot.scheme.reps_low = reps_low;
            effective_slot.scheme.reps_high = reps_high;
            effective_slot.scheme.sets = match &accessory_sets {
                Some(sets) => sets[position],
                None => effective_slot.scheme.sets + added,
            };
            let adjusted = candidate.e1rm_basis.as_ref().map(|basis| {
                modifiers::adjust(
                    basis.kg,
                    &effective_slot,
                    candidate,
                    &input.modifiers,
                    &input.settings.modifiers,
                )
            });
            if let Some(adj) = &adjusted {
                for limitation in &adj.limitations {
                    load_limitations.push(format!("{limitation}:{}", slot.id));
                }
            }
            let reduced = programme::reduce_slot(input, &effective_slot, candidate, adjusted);
            if reduced.reduced {
                load_adjustment_outcome.applied = true;
            }
            if candidate.load_adjustment.injury_ceiling < 1.0 {
                load_adjustment_outcome.injury_ceiling_applied = true;
            }
            if reduced.lift_stepped {
                load_adjustment_outcome
                    .lift_reduced
                    .push(candidate.exercise_id.clone());
            }
            load_adjustment_outcome
                .per_lift
                .insert(candidate.exercise_id.clone(), reduced.per_lift.clone());
            effective_slot.scheme.sets = reduced.sets;
            effective_slots.push(effective_slot);
            reduced_slots.push(reduced);
        }

        // Trims (schema v8): exposure, MRV, spinal, in pipeline
        // order, over the reduced winner. A spinal-removed slot
        // leaves the assignment whole; its reduction provenance
        // stays in diagnostics, as the notes require.
        let trim_items: Vec<programme::TrimItem> = choices
            .iter()
            .enumerate()
            .map(|(position, choice)| {
                let slot = &effective_slots[position];
                let candidate = &input.slots[choice.slot_index].candidates[choice.candidate_index];
                programme::TrimItem {
                    slot_id: slot.id.clone(),
                    exercise_id: candidate.exercise_id.clone(),
                    essential: slot.essential,
                    volume_target_key: candidate.volume_target_key.clone(),
                    sets: reduced_slots[position].sets,
                    spinal_cost: candidate.spinal_cost,
                    reps_low: slot.scheme.reps_low,
                    effective_rir: reduced_slots[position].effective_rir,
                    under_mev_touched: evaluation
                        .under_mev
                        .exercise_ids
                        .contains(&candidate.exercise_id),
                }
            })
            .collect();
        let trim_result = programme::apply_trims(input, &trim_items);

        // Session fit (schema v9, issue #96 PR C): top-set
        // structure and load solving first (technique scales the
        // structured groups, per MOD-TECH-001), then
        // technique, warm-up ramps from the throttled load,
        // minimum, time fit, and the group resize the fit cuts
        // can require. Selection never saw any of this.
        let mut winners: Vec<WinnerWork> = Vec::new();
        let mut fit_items: Vec<session_fit::FitItem> = Vec::new();
        for (position, choice) in choices.iter().enumerate() {
            if trim_result.removed[position] {
                continue;
            }
            let candidate = &input.slots[choice.slot_index].candidates[choice.candidate_index];
            let reduced = &reduced_slots[position];
            let mut effective_slot = effective_slots[position].clone();
            effective_slot.scheme.sets = trim_result.sets[position];
            let slot = &effective_slot;
            let top = if slot.group_shape.is_empty() {
                top_set::decide(
                    slot,
                    candidate,
                    &input.constraints.top_set,
                    &input.modifiers,
                    reduced.adjusted.as_ref(),
                    input
                        .deload
                        .derived
                        .as_ref()
                        .is_some_and(|derived| derived.applied.is_some()),
                    reduced.hold_raised,
                    reduced.load_reduction.rir_bump,
                    reduced.effective_rir,
                )
            } else {
                let hold_floor = input
                    .back_flare
                    .as_ref()
                    .filter(|_| candidate.back_flare_policy == BackFlarePolicy::Hold)
                    .map(|flare| match flare.severity {
                        FlareSeverity::Mild => input.settings.modifiers.mild_flare_rir_floor,
                        FlareSeverity::Full | FlareSeverity::None => {
                            input.settings.modifiers.flare_rir_floor
                        }
                    });
                top_set::shaped(
                    slot,
                    candidate,
                    &top_set::ShapeLoad {
                        adjusted: reduced.adjusted.as_ref(),
                        effective_rir: reduced.effective_rir,
                        supplied_ratio: reduced.load_reduction.supplied_load_ratio,
                        hold_floor,
                        dose_load_kg: reduced.dose.map(|dose| dose.load_kg()),
                        sets: slot.scheme.sets,
                    },
                )
            };
            let mut solved = loads::solve(
                slot,
                candidate,
                reduced.adjusted.clone(),
                reduced.effective_rir,
                reduced.load_reduction.supplied_load_ratio,
            );
            if let Some(dose) = reduced.dose {
                // The erector-dose ceiling is the load, whatever
                // the basis solved: bodyweight or added kg,
                // never an unknown (DEC-SPINE-07).
                solved.load_kg = Some(dose.load_kg());
                solved.unknown_reason = None;
                solved.needs_load_basis = false;
            }
            let (load, summary_load) = classify_fit_load(input, candidate, reduced, &solved);
            let summary_rir = top
                .as_ref()
                .filter(|block| {
                    block.status == crate::output::TopSetStatus::Applied && block.top_set.is_some()
                })
                .and_then(|block| {
                    block
                        .back_offs
                        .last()
                        .or(block.top_set.as_ref())
                        .and_then(|group| group.rir)
                })
                .or(solved.effective_rir);
            fit_items.push(session_fit::FitItem {
                slot_id: slot.id.clone(),
                exercise_id: candidate.exercise_id.clone(),
                essential: slot.essential,
                pattern: candidate.pattern.clone(),
                power: slot.scheme.power || slot.scheme.rir_low.is_none(),
                sets: slot.scheme.sets,
                rest_seconds: slot.scheme.rest_seconds,
                reps_low: slot.scheme.reps_low,
                effective_rir: summary_rir,
                load,
                load_kg: summary_load,
                cumulative_factor: reduced.cumulative_factor,
                rounding_increment_kg: candidate.rounding_increment_kg,
                top_set: top,
                warmup_count: 0,
                spinal_cost: candidate.spinal_cost,
                direct_erector: candidate.direct_erector,
                primary_compound: candidate.primary_compound,
                rir_window: candidate.rir_window,
                dose: reduced.dose,
                technique_ratio: 1.0,
                technique_factor: None,
                rationale_refs: Vec::new(),
            });
            winners.push(WinnerWork {
                position,
                slot: effective_slot,
                solved,
                warmups: Vec::new(),
            });
        }
        let (technique_outcome, technique_warning) =
            session_fit::apply_technique(input, &mut fit_items);
        // Warm-up ramps derive from the throttled heaviest load,
        // per MOD-TECH-001; the fit
        // estimate counts the rungs actually prescribed.
        for (winner, item) in winners.iter_mut().zip(fit_items.iter_mut()) {
            let candidate = &input.slots[choices[winner.position].slot_index].candidates
                [choices[winner.position].candidate_index];
            let heaviest = item
                .top_set
                .as_ref()
                .and_then(|block| {
                    block
                        .top_set
                        .iter()
                        .chain(&block.back_offs)
                        .filter_map(|group| group.load_kg)
                        .reduce(f64::max)
                })
                .or(item.load_kg);
            winner.warmups =
                warmup::ramp(&winner.slot, candidate, heaviest, &input.settings.warmup);
            item.warmup_count = winner.warmups.len();
        }
        let mut kept = vec![true; fit_items.len()];
        let (minimum_outcome, minimum_warning) =
            session_fit::apply_minimum(input, &mut fit_items, &mut kept);
        let (time_fit_outcome, time_fit_warning) =
            session_fit::apply_time_fit(input, &mut fit_items, &mut kept);
        let resize_warnings =
            session_fit::resize_top_set_groups(&mut fit_items, input.session_fit.protect_top_set);

        let mut assignment: Vec<SlotAssignment> = Vec::new();
        // Injury-preference top-set safety override (issue #105):
        // derive it from the final prescribed sets so the active
        // injury load describes the session actually prescribed.
        let mut main_assignment_index: Option<usize> = None;
        let mut main_candidate: Option<&Candidate> = None;
        let mut final_items: Vec<(&Candidate, f64)> = Vec::new();
        let mut final_spinal_items: Vec<programme::SpinalWeekItem<'_>> = Vec::new();
        let mut emitted: Vec<(crate::input::SlotInput, u32, usize)> = Vec::new();
        let mut final_session_sets: std::collections::BTreeMap<String, f64> = input
            .constraints
            .volume
            .groups
            .iter()
            .map(|group| (group.group.clone(), 0.0))
            .collect();
        for (winner, (item, keep)) in winners
            .into_iter()
            .zip(fit_items.into_iter().zip(kept.iter()))
        {
            if !keep {
                continue;
            }
            let position = winner.position;
            let candidate = &input.slots[choices[position].slot_index].candidates
                [choices[position].candidate_index];
            let reduced = &reduced_slots[position];
            let slot = &winner.slot;
            if let Some(key) = &candidate.volume_target_key {
                if let Some(total) = final_session_sets.get_mut(key) {
                    *total += f64::from(item.sets);
                }
            }
            if slot.role == Role::Main && main_assignment_index.is_none() {
                main_assignment_index = Some(assignment.len());
                main_candidate = Some(candidate);
            }
            final_items.push((candidate, f64::from(item.sets)));
            final_spinal_items.push(programme::SpinalWeekItem {
                exercise_id: candidate.exercise_id.as_str(),
                sets: item.sets,
                reps_low: item.reps_low,
                effective_rir: item.effective_rir,
                spinal_cost: candidate.spinal_cost,
            });
            if winner.solved.needs_load_basis {
                warnings.push(Warning {
                    code: "needs_load_basis".to_string(),
                    message: format!(
                        "slot {} ({}) has no e1RM basis; load unknown, not invented",
                        slot.id, candidate.exercise_id
                    ),
                    slot_id: Some(slot.id.clone()),
                });
            }
            emitted.push((winner.slot.clone(), item.sets, winner.warmups.len()));
            let mut load_reduction = reduced.load_reduction.clone();
            load_reduction.technique_ratio = item.technique_ratio;
            load_reduction.technique_factor = item.technique_factor;
            load_reduction.supplied_load_ratio *= item.technique_ratio;
            for reference in trim_result.rationale_refs[position]
                .iter()
                .chain(item.rationale_refs.iter())
            {
                if !load_reduction.rationale_refs.contains(reference) {
                    load_reduction.rationale_refs.push(reference.clone());
                }
            }
            // The assignment load is the core-known load after
            // technique (dose ceiling included): e1RM-solved and
            // validated supplied bases alike, so conversion never
            // scales a load the core has not decided.
            let load_kg = if item.dose.is_some() {
                item.dose.map(|dose| dose.load_kg())
            } else if winner.solved.load_kg.is_some() {
                item.load_kg
            } else {
                None
            };
            // What the item is printed with: a structured item shows its
            // last group, a plain one the effective RIR (the scheme's
            // when there is none; power work states none).
            let group = load_kg.and_then(|_| item.top_set.as_ref().and_then(final_group));
            let printed = group.unwrap_or_else(|| {
                (
                    load_kg,
                    item.effective_rir.map(u32::from).or_else(|| {
                        (!slot.scheme.power)
                            .then(|| slot.scheme.rir_low.map(u32::from))
                            .flatten()
                    }),
                )
            });
            assignment.push(SlotAssignment {
                slot_id: slot.id.clone(),
                exercise_id: candidate.exercise_id.clone(),
                sets: item.sets,
                reps_low: slot.scheme.reps_low,
                reps_high: slot.scheme.reps_high,
                dup_scheme_name: programme::final_scheme(slot, candidate)
                    .map(|(name, _, _, _)| name),
                under_mev_added_sets: evaluation
                    .under_mev_added
                    .get(position)
                    .copied()
                    .unwrap_or(0),
                accessory_fill_sets: accessory_fill_sets[position],
                accessory_capped_sets: accessory_capped_sets[position],
                load_reduction,
                flare_state: reduced.flare_state,
                dose: item.dose,
                load_stack_capped: reduced.stack_capped,
                rir_low: slot.scheme.rir_low,
                rir_high: slot.scheme.rir_high,
                load_kg,
                load_unknown_reason: winner.solved.unknown_reason.clone(),
                needs_load_basis: winner.solved.needs_load_basis,
                adjusted_e1rm_kg: winner.solved.adjusted.as_ref().map(|a| a.e1rm_kg),
                effective_rir: item.effective_rir,
                modifier_reasons: winner
                    .solved
                    .adjusted
                    .as_ref()
                    .map_or_default(|a| a.reasons.clone()),
                warmups: winner.warmups,
                velocity: crate::velocity::choose(
                    input,
                    &crate::velocity::Prescribed {
                        exercise_id: &candidate.exercise_id,
                        reps_low: slot.scheme.reps_low,
                        reps_high: slot.scheme.reps_high,
                        load_kg: printed.0,
                        rir: printed.1,
                    },
                ),
                top_set: item.top_set,
            });
        }
        if let (Some(index), Some(candidate)) = (main_assignment_index, main_candidate) {
            let lift_not_eligible = candidate.top_set_lift_ineligible;
            let injury_load_active =
                evaluator::injury_load_for_sets(input, &final_items).is_some_and(|load| load > 0.0);
            if lift_not_eligible && injury_load_active {
                if let Some(block) = assignment[index].top_set.as_mut() {
                    // Outside policy becomes fallback/safety_override
                    // under either intent (RESOLVER-ALGORITHM.md
                    // §8.2, DEC-RESOLVER-40); other blockers keep
                    // their existing statuses.
                    if block.reason.as_deref() == Some("outside_policy") {
                        block.status = TopSetStatus::Fallback;
                        block.reason = Some("safety_override".to_string());
                    }
                }
            }
        }
        // Reduction/trim warnings, in the documented wording.
        // Conversion re-inserts each at its documented pipeline
        // position; core order here is
        // injury/per-lift, back-flare, continuity, load-stack, trims.
        // Deload/suggestion warnings are adapter-composed from the
        // structured outcomes (schema v23).
        if let Some(warning) = programme::load_adjustment_warning(&load_adjustment_outcome) {
            warnings.push(warning);
        }
        let (back_flare_outcome, back_flare_warning) =
            programme::back_flare_outcome(input, &chosen, &reduced_slots);
        if let Some(warning) = back_flare_warning {
            warnings.push(warning);
        }
        let (continuity_outcome, continuity_warning) =
            programme::continuity_outcome(input, &chosen, &reduced_slots);
        if let Some(warning) = continuity_warning {
            warnings.push(warning);
        }
        let (load_stack_outcome, load_stack_warning) =
            programme::load_stack_outcome(input, &chosen, &reduced_slots);
        if let Some(warning) = load_stack_warning {
            warnings.push(warning);
        }
        warnings.extend(trim_result.warnings.iter().cloned());
        let deload_outcome = programme::deload_outcome(input, &reduced_slots);
        let deload_suggestion_outcome = programme::deload_suggestion_outcome(input);
        // Session-fit warnings (schema v9), in stage order;
        // conversion separates them for pipeline re-insertion.
        for warning in [technique_warning, minimum_warning, time_fit_warning]
            .into_iter()
            .flatten()
        {
            warnings.push(warning);
        }
        warnings.extend(resize_warnings);
        let emitted_refs: Vec<(&crate::input::SlotInput, u32, usize)> = emitted
            .iter()
            .map(|(slot, sets, warmups)| (slot, *sets, *warmups))
            .collect();
        let time_estimate = time::estimate_minutes(&emitted_refs, &input.settings.time);
        // Ledger and time describe the session actually prescribed
        // (final sets after deload/back-flare/trims); the quality
        // key's volume/time remain selection-time, pre-reduction.
        let volume_ledger = volume::ledger(input, &final_session_sets);
        let mut limitations = evaluation.breakdown.limitations.clone();
        limitations.extend(load_limitations);
        let accessory_shape = input.resolved_accessory_shape.as_ref().map(|shape| {
            let added_sets = accessory_fill_sets.iter().sum();
            let seconds: f64 = choices
                .iter()
                .zip(accessory_sets.iter().flatten())
                .map(|(choice, sets)| {
                    let rest = input.slots[choice.slot_index].scheme.rest_seconds;
                    f64::from(*sets)
                        * (f64::from(input.session_fit.config.set_seconds)
                            + f64::from(rest.unwrap_or(0)))
                })
                .sum();
            AccessoryShapeOutcome {
                target_minutes: input.session_fit.minimum.target_minutes.unwrap_or(0),
                before_minutes: shape.before_minutes,
                after_minutes: session_fit::round1(seconds / 60.0),
                retained_slot_ids: shape.retained_slot_ids.clone(),
                omitted_slot_ids: shape.omitted_slot_ids.clone(),
                removed_sets: shape
                    .pool_sets
                    .saturating_sub(shape.shaped_sets + added_sets),
                added_sets,
            }
        });
        let spinal_week = programme::spinal_week(input, &final_spinal_items);
        let verdict = Box::new(crate::verdict::judge(input, &assignment, &spinal_week));
        Ok(ResolverOutput::Resolved {
            schema_version: SUPPORTED_SCHEMA_VERSION,
            assignment,
            adapter: Box::new(adapter_facts(input)),
            omitted_required_patterns,
            volume_ledger,
            time_estimate_minutes: time_estimate,
            verdict,
            load_catalogue: None,
            load_catalogue_error: None,
            diagnostics: Diagnostics {
                accessory_shape,
                ..diagnostics_base(
                    Some(evaluation.breakdown),
                    limitations,
                    undulation_outcome,
                    evaluation.under_mev.clone(),
                    deload_outcome,
                    deload_suggestion_outcome,
                    load_adjustment_outcome,
                    back_flare_outcome,
                    load_stack_outcome,
                    Some(trim_result.outcome),
                    Some(spinal_week),
                    technique_outcome,
                    minimum_outcome,
                    time_fit_outcome,
                    continuity_outcome,
                    accessory_outcome.clone(),
                )
            },
            warnings,
        })
    } else {
        let (constraint, detail) =
            classify_infeasibility(input, &searchable, result.stats, &mut warnings);
        // Fail clearly: a rescued session that still cannot
        // resolve names the attempt, never a bare constraint.
        let detail = if accessory_plan.is_some() {
            format!("accessory-only rescue attempted and infeasible: {detail}")
        } else {
            detail
        };
        Ok(ResolverOutput::Infeasible {
            schema_version: SUPPORTED_SCHEMA_VERSION,
            infeasibility: Infeasibility {
                constraint,
                slot_id: None,
                detail,
            },
            diagnostics: diagnostics_base(
                None,
                Vec::new(),
                None,
                crate::output::UnderMevOutcome::default(),
                None,
                None,
                crate::output::LoadAdjustmentOutcome::default(),
                None,
                crate::output::LoadStackOutcome {
                    floor: input.settings.modifiers.automatic_load_stack_floor,
                    capped: Vec::new(),
                },
                None,
                None,
                None,
                None,
                None,
                programme::continuity_outcome(input, &[], &[]).0,
                accessory_plan
                    .as_ref()
                    .map_or_else(AccessoryOnlyOutcome::default, |plan| {
                        plan.outcome(input, AccessoryOnlyStatus::Infeasible)
                    }),
            ),
            warnings,
        })
    }
}

#[cfg(test)]
#[allow(clippy::pedantic)]
mod tests {
    use super::*;
    use crate::input::{ChooseOneGroup, Role};
    use crate::test_support::{candidate, input, slot};

    fn resolved(output: ResolverOutput) -> (Vec<String>, Diagnostics, Vec<Warning>) {
        match output {
            ResolverOutput::Resolved {
                assignment,
                diagnostics,
                warnings,
                ..
            } => (
                assignment
                    .iter()
                    .map(|a| format!("{}={}", a.slot_id, a.exercise_id))
                    .collect(),
                diagnostics,
                warnings,
            ),
            other => panic!("expected resolved, got {other:?}"),
        }
    }

    #[test]
    fn main_empty_is_typed_infeasible_non_main_skips() {
        let mut doc = input();
        let mut vetoed = candidate("a", "squat");
        vetoed.vetoed = true;
        doc.slots[0].candidates = vec![vetoed];
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible { infeasibility, .. } => {
                assert_eq!(
                    infeasibility.constraint,
                    InfeasibleConstraint::NoEligibleCandidate
                );
                assert_eq!(infeasibility.slot_id.as_deref(), Some("main"));
            }
            other => panic!("expected infeasible, got {other:?}"),
        }

        // Same empty pool on a non-essential slot: skipped + warning,
        // session still resolves.
        let mut doc = input();
        let mut vetoed = candidate("x", "core");
        vetoed.vetoed = true;
        doc.slots
            .push(slot("core", Role::Accessory, false, vec![vetoed]));
        let (assignment, _, warnings) = resolved(resolve_document(&doc).unwrap());
        assert_eq!(assignment.len(), 1);
        assert!(warnings
            .iter()
            .any(|w| w.code == "slot_skipped_no_eligible_candidate"));
    }

    fn accessory_doc() -> crate::ResolverInput {
        // Main pool emptied (injury/veto), essential support still
        // eligible, two accessory slots: the rescue must omit both
        // essential slots and fill the accessories.
        let mut doc = input();
        let mut vetoed = candidate("a", "squat");
        vetoed.vetoed = true;
        doc.slots[0].candidates = vec![vetoed];
        doc.slots.push(slot(
            "support",
            Role::Secondary,
            true,
            vec![candidate("bench", "horizontal_push")],
        ));
        for (id, pattern) in [("row", "horizontal_pull"), ("curl", "elbow_flexion")] {
            let mut acc = slot(id, Role::Accessory, false, vec![candidate(id, pattern)]);
            acc.scheme.sets = 2;
            acc.scheme.rest_seconds = Some(60);
            doc.slots.push(acc);
        }
        doc.constraints.required_patterns = vec!["squat".into()];
        doc.constraints.volume.groups.clear();
        doc
    }

    fn explicit_accessory_doc() -> crate::ResolverInput {
        // Schema v24 explicit accessory-only shape: adapter-shaped
        // non-essential slots, no required patterns, typed request
        // with a profile-maximum target (75, not a YAML minimum
        // target), non-hinge-day flag in the typed mapping.
        let mut doc = input();
        doc.session.session_type = "accessory".to_string();
        doc.session
            .hinge_day_by_type
            .insert("accessory".to_string(), false);
        doc.slots = vec![
            slot(
                "acc_row",
                Role::Accessory,
                false,
                vec![candidate("row", "horizontal_pull")],
            ),
            slot(
                "acc_curl",
                Role::Accessory,
                false,
                vec![candidate("curl", "elbow_flexion")],
            ),
        ];
        doc.constraints.required_patterns = Vec::new();
        doc.constraints.volume.groups.clear();
        doc.session_fit.minimum.requested = true;
        doc.session_fit.minimum.target_minutes = Some(75);
        doc.session_fit.minimum.accessories_only = true;
        doc.accessory_shape = Some(shape_facts(&doc, &[]));
        doc
    }

    fn shape_facts(
        doc: &crate::ResolverInput,
        trained: &[(&str, &str)],
    ) -> crate::input::AccessoryShapeFacts {
        crate::input::AccessoryShapeFacts {
            slot_patterns: doc
                .slots
                .iter()
                .map(|slot| crate::input::AccessorySlotPattern {
                    slot_id: slot.id.clone(),
                    pattern: slot.candidates[0].pattern.clone().unwrap_or_default(),
                })
                .collect(),
            history: trained
                .iter()
                .map(|(date, pattern)| crate::input::PatternTrained {
                    date: (*date).to_string(),
                    pattern: (*pattern).to_string(),
                })
                .collect(),
        }
    }

    #[test]
    fn explicit_accessory_only_resolves_shaped_slots() {
        let doc = explicit_accessory_doc();
        let (assignment, diagnostics, warnings) = resolved(resolve_document(&doc).unwrap());
        assert_eq!(
            assignment,
            vec!["acc_row=row".to_string(), "acc_curl=curl".to_string()]
        );
        let minimum = diagnostics.minimum.expect("minimum outcome");
        assert!(minimum.accessories_only);
        assert_eq!(minimum.target_minutes, 75);
        assert_eq!(minimum.status, "already_short");
        assert!(!warnings.iter().any(|w| w.code == "minimum_session"));
        assert!(!diagnostics.accessory_only.applied);
    }

    #[test]
    fn explicit_accessory_only_caps_the_under_mev_addition() {
        // The row arrives shaped to the cap (4) and is under MEV,
        // so the obligation adds a fifth set; the cap takes it back
        // before the ledger, spinal week and time are derived.
        let mut doc = explicit_accessory_doc();
        doc.slots[0].scheme.sets = 4;
        doc.slots[1].scheme.sets = 2;
        let mut unchanged = doc.clone();
        unchanged.under_mev.enabled = false;
        doc.under_mev.enabled = true;
        doc.under_mev.add_sets = 1;
        doc.under_mev.groups = vec![crate::input::UnderMevGroup {
            group: "horizontal_pull".to_string(),
            mev: 4.0,
            average_sets: 1.0,
            weeks: 3,
            status: crate::input::LandmarkStatus::Under,
            blocked_region: None,
        }];
        let facts = |doc: &crate::ResolverInput| match resolve_document(doc).unwrap() {
            ResolverOutput::Resolved {
                assignment,
                volume_ledger,
                time_estimate_minutes,
                diagnostics,
                ..
            } => (
                assignment,
                volume_ledger,
                time_estimate_minutes,
                diagnostics,
            ),
            other => panic!("expected resolved, got {other:?}"),
        };
        let (capped, ledger, minutes, diagnostics) = facts(&doc);
        assert_eq!(capped[0].under_mev_added_sets, 1);
        assert_eq!((capped[0].sets, capped[0].accessory_capped_sets), (4, 1));
        // The curl is filled toward the target, up to the cap.
        assert_eq!((capped[1].sets, capped[1].accessory_fill_sets), (4, 2));
        // Not the rescue: its outcome stays unapplied.
        assert!(!diagnostics.accessory_only.applied);
        let (_, plain_ledger, plain_minutes, plain) = facts(&unchanged);
        assert_eq!(ledger, plain_ledger);
        assert_eq!(diagnostics.spinal_week, plain.spinal_week);
        assert!((minutes - plain_minutes).abs() < f64::EPSILON);

        // Below the cap the addition stands.
        doc.slots[0].scheme.sets = 3;
        let (added, ..) = facts(&doc);
        assert_eq!((added[0].sets, added[0].accessory_capped_sets), (4, 0));
    }

    /// The shaping pass alone: these synthetic documents state their
    /// volume facts directly, so the whole `prepare` does not apply.
    fn shape_of(doc: &crate::ResolverInput) -> Result<crate::ResolverInput, crate::ResolveError> {
        let mut out = doc.clone();
        crate::accessory_shape::prepare_accessory_shape(&mut out)?;
        Ok(out)
    }

    /// The prepared shape of `doc`: kept ids and their sets.
    fn shaped(doc: &crate::ResolverInput) -> Vec<(String, u32)> {
        shape_of(doc)
            .unwrap()
            .slots
            .iter()
            .map(|slot| (slot.id.clone(), slot.scheme.sets))
            .collect()
    }

    #[test]
    fn accessory_shape_keeps_the_least_recently_trained_that_fit() {
        let mut doc = explicit_accessory_doc();
        for slot in &mut doc.slots {
            slot.scheme.sets = 3;
            slot.scheme.rest_seconds = Some(0);
        }
        doc.session_fit.config.set_seconds = 60;
        doc.session_fit.config.pattern_history_days = 14;
        // Room for one three-set slot only.
        doc.session_fit.minimum.target_minutes = Some(4);
        // Rows were just trained, curls never: curls win despite
        // coming later in the template.
        doc.accessory_shape = Some(shape_facts(&doc, &[("2027-01-03", "horizontal_pull")]));
        doc.session.date = "2027-01-04".to_string();
        assert_eq!(shaped(&doc), vec![("acc_curl".to_string(), 3)]);

        // A row outside the history window does not count as
        // trained, so template order decides.
        doc.accessory_shape = Some(shape_facts(&doc, &[("2026-11-01", "horizontal_pull")]));
        assert_eq!(shaped(&doc), vec![("acc_row".to_string(), 3)]);

        // Power slots rank last whatever their history.
        doc.slots[0].scheme.power = true;
        assert_eq!(shaped(&doc), vec![("acc_curl".to_string(), 3)]);
    }

    #[test]
    fn accessory_shape_caps_sets_and_refuses_an_impossible_target() {
        let mut doc = explicit_accessory_doc();
        doc.slots[0].scheme.sets = 6;
        doc.slots[1].scheme.sets = 2;
        let cap = doc.session_fit.config.accessory_max_sets;
        assert_eq!(shaped(&doc)[0].1, cap);

        doc.session_fit.config.set_seconds = 600;
        doc.session_fit.minimum.target_minutes = Some(1);
        assert!(shape_of(&doc).is_err());
    }

    #[test]
    fn accessory_shape_and_its_request_travel_together() {
        let mut doc = explicit_accessory_doc();
        doc.accessory_shape = None;
        assert!(shape_of(&doc).is_err());

        let mut doc = explicit_accessory_doc();
        doc.session_fit.minimum.accessories_only = false;
        assert!(shape_of(&doc).is_err());
    }

    #[test]
    fn accessory_shape_is_reported_with_its_fill() {
        let mut doc = explicit_accessory_doc();
        doc.slots[0].scheme.sets = 2;
        doc.slots[1].scheme.sets = 2;
        let output = resolve_document(&shape_of(&doc).unwrap()).unwrap();
        let (_, diagnostics, _) = resolved(output);
        let shape = diagnostics.accessory_shape.expect("shape outcome");
        assert_eq!(shape.retained_slot_ids, vec!["acc_row", "acc_curl"]);
        assert!(shape.omitted_slot_ids.is_empty());
        assert!(shape.added_sets > 0);
        assert_eq!(shape.removed_sets, 0);
    }

    #[test]
    fn explicit_accessory_only_emptied_slots_omit_and_all_empty_fails() {
        // Injury/veto empties one shaped slot: omitted, the rest
        // still resolves.
        let mut doc = explicit_accessory_doc();
        doc.slots[1].candidates[0].vetoed = true;
        let (assignment, _, warnings) = resolved(resolve_document(&doc).unwrap());
        assert_eq!(assignment, vec!["acc_row=row".to_string()]);
        assert!(warnings
            .iter()
            .any(|w| w.code == "slot_skipped_no_eligible_candidate"));

        // Every shaped slot emptied: typed infeasibility, never
        // an empty session.
        let mut doc = explicit_accessory_doc();
        for slot in &mut doc.slots {
            slot.candidates[0].vetoed = true;
        }
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible { infeasibility, .. } => {
                assert_eq!(
                    infeasibility.constraint,
                    InfeasibleConstraint::NoEligibleCandidate
                );
                assert!(infeasibility
                    .detail
                    .contains("explicit accessory-only session infeasible"));
            }
            other => panic!("expected infeasible, got {other:?}"),
        }
    }

    #[test]
    fn explicit_accessory_only_shape_is_validated_typed() {
        // Essential/main work, required patterns, include_main or
        // a non-YAML target without the typed shape are invalid.
        let mut doc = explicit_accessory_doc();
        doc.slots.push(slot(
            "support",
            Role::Secondary,
            true,
            vec![candidate("bench", "horizontal_push")],
        ));
        assert!(resolve_document(&doc).is_err());

        let mut doc = explicit_accessory_doc();
        doc.constraints.required_patterns = vec!["horizontal_pull".into()];
        assert!(resolve_document(&doc).is_err());

        let mut doc = explicit_accessory_doc();
        doc.session_fit.minimum.include_main = true;
        assert!(resolve_document(&doc).is_err());

        let mut doc = explicit_accessory_doc();
        doc.session_fit.minimum.accessories_only = false;
        assert!(resolve_document(&doc).is_err());
    }

    #[test]
    fn accessory_only_rescue_omits_essential_and_fills_within_caps() {
        let doc = accessory_doc();
        let output = resolve_document(&doc).unwrap();
        let (assignment, diagnostics, warnings) = resolved(output.clone());
        assert_eq!(
            assignment,
            vec!["row=row".to_string(), "curl=curl".to_string()]
        );
        let outcome = &diagnostics.accessory_only;
        assert!(outcome.applied);
        assert_eq!(outcome.status, AccessoryOnlyStatus::Partial);
        assert_eq!(outcome.main_slot_id.as_deref(), Some("main"));
        assert_eq!(
            outcome.omitted_essential_slot_ids,
            vec!["main".to_string(), "support".to_string()]
        );
        assert_eq!(outcome.target_minutes, 30); // smallest minimum target
                                                // 2 slots x 2 sets x 90s = 6.0; filled to the per-slot
                                                // cap of 4 each = 12.0, short of target: partial.
        assert_eq!(outcome.before_minutes, 6.0);
        assert_eq!(outcome.after_minutes, 12.0);
        assert_eq!(outcome.added_sets, 4);
        assert!(warnings.iter().any(|w| w.code == "accessory_only_fallback"));
        if let ResolverOutput::Resolved {
            assignment,
            omitted_required_patterns,
            ..
        } = &output
        {
            assert!(assignment.iter().all(|a| a.accessory_fill_sets == 2));
            assert_eq!(omitted_required_patterns, &vec!["squat".to_string()]);
        } else {
            panic!("expected resolved");
        }
    }

    #[test]
    fn accessory_only_fill_reaches_target_and_caps_template_sets() {
        let mut doc = accessory_doc();
        doc.session_fit.minimum.requested = true;
        doc.session_fit.minimum.target_minutes = Some(30);
        doc.session_fit.time_fit.target_minutes = 12;
        doc.slots[2].scheme.sets = 6; // row: capped to 4, no fill
        let output = resolve_document(&doc).unwrap();
        let (_, diagnostics, _) = resolved(output.clone());
        let outcome = &diagnostics.accessory_only;
        assert_eq!(outcome.status, AccessoryOnlyStatus::Applied);
        assert_eq!(outcome.capped_sets, 2);
        assert_eq!(outcome.after_minutes, 12.0);
        if let ResolverOutput::Resolved { assignment, .. } = &output {
            assert_eq!(assignment[0].accessory_capped_sets, 2);
            assert_eq!(assignment[0].accessory_fill_sets, 0);
            assert_eq!(assignment[1].accessory_fill_sets, 2);
        } else {
            panic!("expected resolved");
        }
    }

    #[test]
    fn accessory_only_disabled_main_empty_stays_infeasible() {
        let mut doc = accessory_doc();
        doc.session_fit.accessory_fallback_enabled = false;
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible {
                infeasibility,
                diagnostics,
                ..
            } => {
                assert_eq!(
                    infeasibility.constraint,
                    InfeasibleConstraint::NoEligibleCandidate
                );
                assert_eq!(
                    diagnostics.accessory_only.status,
                    AccessoryOnlyStatus::NotApplied
                );
            }
            other => panic!("expected infeasible, got {other:?}"),
        }
    }

    #[test]
    fn accessory_only_infeasible_fails_clearly() {
        // Rescue triggered but every accessory busts the spinal
        // cap: typed infeasibility naming the attempt.
        let mut doc = accessory_doc();
        for slot in &mut doc.slots[2..] {
            slot.candidates[0].spinal_cost = Some(100.0);
        }
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible {
                infeasibility,
                diagnostics,
                warnings,
                ..
            } => {
                assert!(
                    infeasibility
                        .detail
                        .starts_with("accessory-only rescue attempted and infeasible:"),
                    "{}",
                    infeasibility.detail
                );
                assert_eq!(
                    diagnostics.accessory_only.status,
                    AccessoryOnlyStatus::Infeasible
                );
                assert!(warnings.iter().any(|w| w.code == "accessory_only_fallback"));
            }
            other => panic!("expected infeasible, got {other:?}"),
        }
        // Nothing accessory eligible at all: same clear failure.
        let mut doc = input();
        let mut vetoed = candidate("a", "squat");
        vetoed.vetoed = true;
        doc.slots[0].candidates = vec![vetoed];
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible {
                infeasibility,
                diagnostics,
                ..
            } => {
                assert!(infeasibility
                    .detail
                    .contains("accessory-only rescue attempted and infeasible"));
                assert_eq!(
                    diagnostics.accessory_only.status,
                    AccessoryOnlyStatus::Infeasible
                );
            }
            other => panic!("expected infeasible, got {other:?}"),
        }
    }

    #[test]
    fn rescue_relaxes_required_pattern_from_filtered_essential_group_option() {
        let mut doc = accessory_doc();
        doc.choose_one_groups = vec![ChooseOneGroup {
            id: "support_pick".into(),
            slot_ids: vec!["support".into(), "row".into()],
        }];
        doc.constraints.required_patterns = vec!["squat".into(), "horizontal_push".into()];
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Resolved {
                assignment,
                omitted_required_patterns,
                diagnostics,
                ..
            } => {
                assert!(diagnostics.accessory_only.applied);
                assert_eq!(
                    diagnostics.accessory_only.omitted_essential_slot_ids,
                    vec!["main".to_string(), "support".to_string()]
                );
                assert!(assignment.iter().any(|entry| entry.slot_id == "row"));
                assert!(omitted_required_patterns.contains(&"squat".to_string()));
                assert!(omitted_required_patterns.contains(&"horizontal_push".to_string()));
            }
            other => panic!("expected resolved, got {other:?}"),
        }
    }

    #[test]
    fn secondary_essential_empty_omits_and_relaxes_required() {
        // Injury-modified session: an essential secondary slot whose
        // pool is emptied (e.g. injury) is omitted with a warning and
        // its required pattern relaxed; the session still resolves.
        let mut doc = input();
        let mut excluded = candidate("bench", "horizontal_push");
        excluded.injury_excluded = true;
        doc.slots
            .push(slot("bench_support", Role::Secondary, true, vec![excluded]));
        doc.slots[1].permitted_patterns = vec!["horizontal_push".into()];
        doc.constraints.required_patterns = vec!["squat".into(), "horizontal_push".into()];
        let (assignment, _, warnings) = resolved(resolve_document(&doc).unwrap());
        assert_eq!(assignment.len(), 1);
        assert!(warnings
            .iter()
            .any(|w| w.code == "slot_skipped_no_eligible_candidate"));
        assert!(warnings
            .iter()
            .any(|w| w.code == "required_patterns_relaxed_omitted_slots"));
    }

    #[test]
    fn mapped_pattern_coverage_is_not_over_relaxed() {
        // Required `squat` is covered by a squat_unilateral candidate
        // through its volume-target key: relaxation must keep it (only
        // the omitted slot's horizontal_push relaxes).
        let mut doc = input();
        let mut split = candidate("split_squat", "squat_unilateral");
        split.volume_target_key = Some("squat".into());
        doc.slots[0].candidates = vec![split];
        doc.slots[0].permitted_patterns = vec!["squat_unilateral".into()];
        let mut excluded = candidate("bench", "horizontal_push");
        excluded.injury_excluded = true;
        doc.slots
            .push(slot("bench_support", Role::Secondary, true, vec![excluded]));
        doc.slots[1].permitted_patterns = vec!["horizontal_push".into()];
        doc.constraints.required_patterns = vec!["squat".into(), "horizontal_push".into()];
        let (assignment, _, warnings) = resolved(resolve_document(&doc).unwrap());
        assert_eq!(assignment, vec!["main=split_squat".to_string()]);
        let relaxed = warnings
            .iter()
            .find(|w| w.code == "required_patterns_relaxed_omitted_slots")
            .expect("horizontal_push relaxed");
        assert!(
            relaxed.message.contains("horizontal_push"),
            "{}",
            relaxed.message
        );
        assert!(!relaxed.message.contains("squat"), "{}", relaxed.message);
    }

    #[test]
    fn mapped_pattern_omitted_coverage_relaxes() {
        // Required `knee_flexion` could only be covered by the omitted
        // slot's hamstring_eccentric candidate (mapped key): relax it
        // instead of failing the session infeasible.
        let mut doc = input();
        let mut nordic = candidate("nordic", "hamstring_eccentric");
        nordic.volume_target_key = Some("knee_flexion".into());
        nordic.injury_excluded = true;
        doc.slots
            .push(slot("hamstring", Role::Accessory, true, vec![nordic]));
        doc.slots[1].permitted_patterns = vec!["hamstring_eccentric".into()];
        doc.constraints.required_patterns = vec!["squat".into(), "knee_flexion".into()];
        let (assignment, _, warnings) = resolved(resolve_document(&doc).unwrap());
        assert_eq!(assignment.len(), 1);
        assert!(warnings
            .iter()
            .any(|w| w.code == "required_patterns_relaxed_omitted_slots"
                && w.message.contains("knee_flexion")));
    }

    #[test]
    fn surviving_slot_uncoverable_required_pattern_relaxes() {
        // A multi-pattern accessory slot survives on a safe pattern while
        // every candidate covering the required pattern is injury-excluded.
        // The slot is not omitted, so the old omitted-slot-only relaxation
        // missed it and failed the whole session.
        let mut doc = input();
        let mut pull = candidate("row_pull", "horizontal_pull");
        pull.injury_excluded = true;
        let rear = candidate("rear_ext", "rear_delt_pull");
        let mut row = slot("accessory_row", Role::Accessory, false, vec![pull, rear]);
        row.scheme.sets = 2;
        row.scheme.rest_seconds = Some(60);
        doc.slots.push(row);
        doc.constraints.required_patterns = vec!["squat".into(), "horizontal_pull".into()];
        let output = resolve_document(&doc).unwrap();
        let (assignment, _, warnings) = resolved(output.clone());
        assert_eq!(
            assignment,
            vec!["main=a".to_string(), "accessory_row=rear_ext".to_string()]
        );
        assert!(warnings.iter().any(|w| {
            w.code == "required_patterns_relaxed_unavailable"
                && w.message.contains("horizontal_pull")
        }));
        if let ResolverOutput::Resolved {
            omitted_required_patterns,
            ..
        } = &output
        {
            assert_eq!(
                omitted_required_patterns,
                &vec!["horizontal_pull".to_string()]
            );
        } else {
            panic!("expected resolved");
        }
    }

    #[test]
    fn conflicting_required_patterns_relax_the_later_one() {
        // One choose-one unit is the only cover for two required patterns.
        // Keeping both makes the search impossible; the later pattern relaxes
        // while the earlier one keeps its matching slot.
        let mut doc = input();
        doc.slots.push(slot(
            "opt_a",
            Role::Accessory,
            false,
            vec![candidate("row", "horizontal_pull")],
        ));
        doc.slots.push(slot(
            "opt_b",
            Role::Accessory,
            false,
            vec![candidate("swing", "hinge_ballistic")],
        ));
        doc.choose_one_groups = vec![ChooseOneGroup {
            id: "optional".into(),
            slot_ids: vec!["opt_a".into(), "opt_b".into()],
        }];
        doc.constraints.required_patterns = vec![
            "squat".into(),
            "horizontal_pull".into(),
            "hinge_ballistic".into(),
        ];
        let output = resolve_document(&doc).unwrap();
        let (assignment, _, warnings) = resolved(output.clone());
        assert_eq!(assignment.len(), 2);
        assert!(warnings.iter().any(|w| {
            w.code == "required_patterns_relaxed_unavailable"
                && w.message.contains("hinge_ballistic")
        }));
        if let ResolverOutput::Resolved {
            omitted_required_patterns,
            ..
        } = &output
        {
            assert_eq!(
                omitted_required_patterns,
                &vec!["hinge_ballistic".to_string()]
            );
        } else {
            panic!("expected resolved");
        }
    }

    #[test]
    fn choose_one_group_non_main_empty_skips() {
        let mut doc = input();
        let mut vetoed_a = candidate("x", "core");
        vetoed_a.vetoed = true;
        let mut vetoed_b = candidate("y", "core");
        vetoed_b.vetoed = true;
        doc.slots
            .push(slot("core_a", Role::Accessory, true, vec![vetoed_a]));
        doc.slots
            .push(slot("core_b", Role::Accessory, false, vec![vetoed_b]));
        doc.choose_one_groups = vec![ChooseOneGroup {
            id: "core".into(),
            slot_ids: vec!["core_a".into(), "core_b".into()],
        }];
        let (assignment, _, warnings) = resolved(resolve_document(&doc).unwrap());
        assert_eq!(assignment.len(), 1);
        assert!(warnings
            .iter()
            .any(|w| w.code == "choose_one_group_skipped_no_eligible_candidate"));
    }

    #[test]
    fn spinal_and_required_infeasibility_are_distinguished() {
        // Spinal: spent already over cap.
        let mut doc = input();
        doc.constraints.spinal.spent = 7.0;
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible { infeasibility, .. } => {
                assert_eq!(infeasibility.constraint, InfeasibleConstraint::SpinalCap);
            }
            other => panic!("expected infeasible, got {other:?}"),
        }
        // Required: no candidate covers the required pattern.
        let mut doc = input();
        doc.constraints.required_patterns = vec!["hinge".into()];
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible { infeasibility, .. } => {
                assert_eq!(
                    infeasibility.constraint,
                    InfeasibleConstraint::RequiredPatternUncovered
                );
                assert!(infeasibility.detail.contains("hinge"));
            }
            other => panic!("expected infeasible, got {other:?}"),
        }
    }

    #[test]
    fn budget_exhausted_without_assignment_is_typed() {
        let mut doc = input();
        doc.settings.node_budget = 0;
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Infeasible {
                infeasibility,
                diagnostics,
                ..
            } => {
                assert_eq!(
                    infeasibility.constraint,
                    InfeasibleConstraint::SearchBudgetExhausted
                );
                assert!(diagnostics.search.budget_bound);
            }
            other => panic!("expected infeasible, got {other:?}"),
        }
    }

    #[test]
    fn unknown_basis_is_needs_load_basis_and_selection_is_real() {
        let doc = input();
        match resolve_document(&doc).unwrap() {
            ResolverOutput::Resolved {
                assignment,
                diagnostics,
                warnings,
                ..
            } => {
                assert_eq!(assignment.len(), 1);
                assert_eq!(assignment[0].load_kg, None);
                assert_eq!(
                    assignment[0].load_unknown_reason.as_deref(),
                    Some("no_e1rm_basis")
                );
                assert!(assignment[0].warmups.is_empty());
                assert_eq!(
                    assignment[0].top_set.as_ref().unwrap().status,
                    crate::output::TopSetStatus::NotApplicable
                );
                assert!(warnings.iter().any(|w| w.code == "needs_load_basis"));
                assert!(diagnostics.quality_key.is_some());
                assert_eq!(diagnostics.search_order, vec!["main"]);
                assert!(diagnostics.search.exhaustive);
            }
            other => panic!("expected resolved, got {other:?}"),
        }
    }

    #[test]
    fn malformed_documents_are_invalid_input_not_infeasible() {
        let mut doc = input();
        doc.slots.push(doc.slots[0].clone());
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
        let mut doc = input();
        doc.choose_one_groups = vec![ChooseOneGroup {
            id: "core".into(),
            slot_ids: vec!["missing".into()],
        }];
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
        // Active injury preference without the supplied neutral value:
        // invalid, never a compiled-in substitute.
        let mut doc = input();
        doc.settings.injury_preference.enabled = true;
        doc.settings.injury_preference.active_regions = vec!["low_back".into()];
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
    }

    #[test]
    fn typed_policy_facts_reject_inconsistent_documents() {
        use crate::input::{BackFlareFacts, DoseCeiling, FlareReading, FlareSeverity};
        // Severity/level disagreement: settled severity on a
        // positive level (and vice versa) is malformed, never
        // re-judged in the core.
        let mut doc = input();
        doc.modifiers.flare = Some(FlareReading {
            level: 2,
            severity: FlareSeverity::None,
        });
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
        // A present back-flare block cannot carry settled severity.
        let mut doc = input();
        doc.back_flare = Some(BackFlareFacts {
            level: 2,
            severity: FlareSeverity::None,
            on: None,
            erector_sets: 3,
            erector_dose: DoseCeiling::Bodyweight,
        });
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
        // Zero added kg is the old bodyweight sentinel wearing the
        // typed form: rejected, bodyweight is its own kind.
        let mut doc = input();
        doc.back_flare = Some(BackFlareFacts {
            level: 2,
            severity: FlareSeverity::Full,
            on: None,
            erector_sets: 3,
            erector_dose: DoseCeiling::AddedKg { kg: 0.0 },
        });
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
        // Volume scales must carry tolerance; no filler default.
        let mut doc = input();
        doc.settings.role_quality.volume_usefulness.tolerance = None;
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
    }

    #[test]
    fn continuity_calibration_fact_must_agree_with_its_gates() {
        use crate::input::ContinuityBandStatus;
        // Applied factor that disagrees with median/gates.
        let mut doc = input();
        let medium = &mut doc.modifiers.continuity_calibration.bands.medium;
        medium.status = ContinuityBandStatus::Applied;
        medium.factor = Some(0.90);
        medium.n = 12;
        medium.median = Some(0.98);
        medium.ci_low = Some(0.94);
        medium.ci_high = Some(1.0);
        doc.modifiers.continuity_calibration.n_total = 12;
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
        // A band that did not apply carries no factor.
        let mut doc = input();
        doc.modifiers.continuity_calibration.bands.short.factor = Some(0.99);
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
        // Status inconsistent with the counts.
        let mut doc = input();
        doc.modifiers.continuity_calibration.bands.medium.status = ContinuityBandStatus::Uncertain;
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
        // n_total disagrees with the band counts.
        let mut doc = input();
        doc.modifiers.continuity_calibration.n_total = 3;
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
        // Unordered cut-points.
        let mut doc = input();
        doc.settings.modifiers.continuity_short_gap_days = 28;
        assert_eq!(resolve_document(&doc).unwrap_err().code(), "invalid_input");
    }

    #[test]
    fn continuity_outcome_names_calibrated_and_short_items() {
        use crate::input::{ContinuityAnchor, ContinuityBandStatus};
        let mut doc = input();
        let medium = &mut doc.modifiers.continuity_calibration.bands.medium;
        medium.status = ContinuityBandStatus::Applied;
        medium.factor = Some(0.98);
        medium.n = 12;
        medium.median = Some(0.98);
        medium.ci_low = Some(0.94);
        medium.ci_high = Some(1.0);
        medium.reason = "calibrated from 12 return(s)".into();
        doc.modifiers.continuity_calibration.n_total = 12;
        doc.slots[0].candidates[0].continuity = Some(ContinuityAnchor {
            gap_days: Some(40),
            anchor_load_kg: None,
            anchor_e1rm_kg: None,
        });
        let (_, diagnostics, warnings) = resolved(resolve_document(&doc).unwrap());
        assert!(diagnostics.continuity.applied);
        assert_eq!(diagnostics.continuity.items.len(), 1);
        let item = &diagnostics.continuity.items[0];
        assert_eq!(item.factor, 0.98);
        assert!(item.calibrated);
        assert!(warnings.iter().any(|w| w.code == "continuity"
            && w.message
                .contains("calibrated from 12 returns (fixed 0.95)")));

        // Short gap: RIR-only at the fixed identity, still stated.
        let mut doc = input();
        doc.slots[0].candidates[0].continuity = Some(ContinuityAnchor {
            gap_days: Some(14),
            anchor_load_kg: None,
            anchor_e1rm_kg: None,
        });
        let (_, diagnostics, warnings) = resolved(resolve_document(&doc).unwrap());
        assert!(!diagnostics.continuity.applied);
        assert_eq!(diagnostics.continuity.items.len(), 1);
        assert_eq!(diagnostics.continuity.items[0].factor, 1.0);
        assert!(warnings
            .iter()
            .any(|w| w.code == "continuity" && w.message.contains("14-day short gap, x1.000")));
    }

    #[test]
    fn injury_preference_safety_override_waives_required_outside_policy_top_set() {
        use crate::input::{DemandLevel, TopSetIntent};
        use std::collections::BTreeMap;

        fn doc(active: bool, intent: TopSetIntent) -> ResolverInput {
            let mut doc = input();
            doc.constraints.top_set.intent = intent;
            let mut only = candidate("a", "squat");
            only.top_set_would_apply = Some(false);
            only.top_set_lift_ineligible = true;
            only.injury_regions = vec!["low_back".into()];
            only.demands
                .insert("axial_spinal".into(), DemandLevel::High);
            doc.slots[0].candidates = vec![only];
            if active {
                doc.settings.injury_preference.enabled = true;
                doc.settings.injury_preference.active_regions = vec!["low_back".into()];
                doc.settings.injury_preference.level_values = BTreeMap::from([
                    ("low".to_string(), 0.0),
                    ("moderate".to_string(), 0.5),
                    ("high".to_string(), 1.0),
                    ("unknown".to_string(), 0.5),
                ]);
                doc.settings.injury_preference.region_weights = BTreeMap::from([(
                    "low_back".to_string(),
                    BTreeMap::from([("axial_spinal".to_string(), 1.0)]),
                )]);
            }
            doc
        }

        fn top_block(output: ResolverOutput) -> (TopSetStatus, Option<String>) {
            match output {
                ResolverOutput::Resolved { assignment, .. } => {
                    let block = assignment[0].top_set.as_ref().unwrap();
                    (block.status, block.reason.clone())
                }
                other => panic!("expected resolved, got {other:?}"),
            }
        }

        assert_eq!(
            top_block(resolve_document(&doc(true, TopSetIntent::Required)).unwrap()),
            (TopSetStatus::Fallback, Some("safety_override".to_string()))
        );

        // Without an active injury load the required top set stays
        // unsatisfied/outside_policy.
        assert_eq!(
            top_block(resolve_document(&doc(false, TopSetIntent::Required)).unwrap()),
            (
                TopSetStatus::Unsatisfied,
                Some("outside_policy".to_string())
            )
        );

        // Preferred intent follows the same outside-policy safety
        // waive per the policy (RESOLVER-ALGORITHM.md §8.2).
        assert_eq!(
            top_block(resolve_document(&doc(true, TopSetIntent::Preferred)).unwrap()),
            (TopSetStatus::Fallback, Some("safety_override".to_string()))
        );
    }
}

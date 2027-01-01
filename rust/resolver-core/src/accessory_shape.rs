//! Accessory-only session shape (schema v30, issue #157 B1).
//!
//! The adapter supplies the whole cross-template accessory pool, each
//! slot's movement pattern and the raw dated pattern history. Which
//! slots the session keeps is decided here, before search: rank by
//! least recently trained (power slots last, template order on ties),
//! keep each slot that still fits the target at its planned sets, then
//! cap the kept slots at the per-slot accessory cap. The fill toward
//! the target runs later on the winner (`resolve::accessory_fill`),
//! where the volume, MRV and spinal caps are known.

use std::collections::{BTreeMap, BTreeSet};

use crate::dates::Date;
use crate::input::{ResolverInput, Role, SlotInput};
use crate::ResolveError;

/// What the shape decided, carried to the output diagnostics.
#[derive(Debug, Clone, PartialEq)]
pub struct ResolvedAccessoryShape {
    /// Estimate of the whole pool at its planned sets.
    pub before_minutes: f64,
    /// Planned sets of the whole pool.
    pub pool_sets: u32,
    /// Planned sets of the kept slots after the cap, before any fill.
    pub shaped_sets: u32,
    /// Kept slot ids, template order.
    pub retained_slot_ids: Vec<String>,
    /// Dropped slot ids, template order.
    pub omitted_slot_ids: Vec<String>,
}

fn invalid(message: &str) -> ResolveError {
    ResolveError::InvalidInput {
        message: message.to_string(),
    }
}

fn minutes<'a>(input: &ResolverInput, slots: impl Iterator<Item = &'a SlotInput>) -> f64 {
    let set_seconds = input.session_fit.config.set_seconds;
    let total: f64 = slots
        .map(|slot| {
            f64::from(slot.scheme.sets)
                * (f64::from(set_seconds) + f64::from(slot.scheme.rest_seconds.unwrap_or(0)))
        })
        .sum();
    crate::session_fit::round1(total / 60.0)
}

/// Prune `out.slots` to the accessory shape. A no-op without an
/// explicit accessory-only request.
///
/// # Errors
/// [`ResolveError::InvalidInput`] when the request and the shape facts
/// disagree, the pool carries main work, or no slot fits the target.
pub fn prepare_accessory_shape(out: &mut ResolverInput) -> Result<(), ResolveError> {
    out.resolved_accessory_shape = None;
    let requested = out.session_fit.minimum.accessories_only;
    let Some(facts) = out.accessory_shape.as_ref() else {
        if requested {
            return Err(invalid(
                "session_fit.minimum.accessories_only requires accessory_shape facts",
            ));
        }
        return Ok(());
    };
    if !requested {
        return Err(invalid(
            "accessory_shape requires session_fit.minimum.accessories_only",
        ));
    }
    let Some(target) = out.session_fit.minimum.target_minutes else {
        return Err(invalid("accessory_shape requires a minimum target"));
    };
    if out
        .slots
        .iter()
        .any(|slot| slot.essential || slot.role == Role::Main)
    {
        return Err(invalid(
            "an explicit accessory-only session must not carry essential or main-role slots",
        ));
    }
    let patterns: BTreeMap<&str, &str> = facts
        .slot_patterns
        .iter()
        .map(|row| (row.slot_id.as_str(), row.pattern.as_str()))
        .collect();
    if out
        .slots
        .iter()
        .any(|slot| !patterns.contains_key(slot.id.as_str()))
    {
        return Err(invalid(
            "accessory_shape.slot_patterns must name every slot",
        ));
    }
    let end = Date::parse_prefix(&out.session.date)
        .map(Date::days_since_epoch)
        .ok_or_else(|| invalid("session date is not a calendar date"))?;
    let window = i64::from(out.session_fit.config.pattern_history_days);
    let mut latest: BTreeMap<&str, i64> = BTreeMap::new();
    for row in &facts.history {
        let day = Date::parse_prefix(&row.date)
            .map(Date::days_since_epoch)
            .ok_or_else(|| invalid("accessory_shape.history date is not a calendar date"))?;
        if day > end || day < end - window {
            continue;
        }
        let entry = latest.entry(row.pattern.as_str()).or_insert(day);
        *entry = (*entry).max(day);
    }
    let mut ranked: Vec<usize> = (0..out.slots.len()).collect();
    // A never-trained pattern (`None`) sorts before any trained day.
    ranked.sort_by_key(|&index| {
        let slot = &out.slots[index];
        (
            slot.scheme.power,
            latest.get(patterns[slot.id.as_str()]).copied(),
            index,
        )
    });
    let mut kept: BTreeSet<usize> = BTreeSet::new();
    for index in ranked {
        let mut trial = kept.clone();
        trial.insert(index);
        if minutes(out, trial.iter().map(|&i| &out.slots[i])) <= f64::from(target) {
            kept = trial;
        }
    }
    if kept.is_empty() {
        return Err(invalid("minimum session shape has no slots"));
    }
    let cap = out.session_fit.config.accessory_max_sets;
    let mut shape = ResolvedAccessoryShape {
        before_minutes: minutes(out, out.slots.iter()),
        pool_sets: out.slots.iter().map(|slot| slot.scheme.sets).sum(),
        shaped_sets: 0,
        retained_slot_ids: Vec::new(),
        omitted_slot_ids: Vec::new(),
    };
    let mut retained: Vec<SlotInput> = Vec::new();
    for (index, mut slot) in std::mem::take(&mut out.slots).into_iter().enumerate() {
        if !kept.contains(&index) {
            shape.omitted_slot_ids.push(slot.id);
            continue;
        }
        slot.scheme.sets = slot.scheme.sets.min(cap);
        shape.shaped_sets += slot.scheme.sets;
        shape.retained_slot_ids.push(slot.id.clone());
        retained.push(slot);
    }
    out.slots = retained;
    out.resolved_accessory_shape = Some(shape);
    Ok(())
}

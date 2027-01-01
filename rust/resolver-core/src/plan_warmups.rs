//! Warm-ups for the edited items of an issued plan (`--plan-only`, issue #157 A3).
//!
//! An amendment changes loads after resolution, so its ramps are rebuilt here from
//! each item's final loads. The item values themselves are read, never changed.

use crate::input::WarmupSettings;
use crate::output::WarmupSet;
use serde::{Deserialize, Serialize};

/// The narrow input: the warm-up settings and the edited items.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanWarmupDocument {
    /// Wire contract version.
    pub schema_version: u32,
    /// Resolved warm-up settings for the plan's date.
    pub warmup: WarmupSettings,
    /// Edited items, answered in order.
    pub items: Vec<EditedItem>,
}

/// The facts of one edited item that its ramp depends on.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EditedItem {
    /// Whether the item is essential.
    pub essential: bool,
    /// Loading increment of the exercise.
    pub load_increment_kg: Option<f64>,
    /// The item's summary load.
    pub load_kg: Option<f64>,
    /// Loads of its set groups, if it has any. The heaviest drives the ramp.
    pub group_loads: Vec<f64>,
}

/// Ramps, one list per input item.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PlanWarmupOutput {
    /// Wire contract version.
    pub schema_version: u32,
    /// Ramps in input order.
    pub warmups: Vec<Vec<WarmupSet>>,
}

/// Build each edited item's ramp.
#[must_use]
pub fn derive(document: &PlanWarmupDocument) -> PlanWarmupOutput {
    let warmups = document
        .items
        .iter()
        .map(|item| {
            let heaviest = item
                .group_loads
                .iter()
                .copied()
                .reduce(f64::max)
                .or(item.load_kg);
            crate::warmup::ramp_for(
                item.essential,
                item.load_increment_kg,
                heaviest,
                &document.warmup,
            )
        })
        .collect();
    PlanWarmupOutput {
        schema_version: document.schema_version,
        warmups,
    }
}

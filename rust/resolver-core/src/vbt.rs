//! VBT target calibration facts returned to the host adapter.
//!
//! The core computes these from raw history; the host converts them
//! into its own target objects and freezes the issued ones. The types
//! are serialization shapes only. Computation lives in `history`.

use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

/// Method version shared with the Python calibration object this replaces.
pub const VBT_METHOD_VERSION: &str = "2.3.0";

/// Calibration-only CLI output for read-only VBT status surfaces.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VbtDocument {
    /// Resolver schema version of the document.
    pub schema_version: u32,
    /// The calibration the resolver would use for the same input.
    pub vbt: VbtCalibrationOut,
}

/// One calibration frame (full history or the recent window).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VbtFrameOut {
    /// Every target the frame produced, in calibration order.
    pub targets: Vec<VbtTargetOut>,
    /// Rows excluded per criterion.
    pub excluded: BTreeMap<String, u64>,
    /// Calibration parameters (frozen into target provenance).
    pub params: VbtParamsOut,
    /// Reasons a lift/rep group produced no target.
    pub notes: Vec<VbtNoteOut>,
}

/// Full-history plus optional distinct recent-window calibration.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VbtCalibrationOut {
    /// Recent-window calibration, when it differs from the full frame.
    pub recent: Option<VbtFrameOut>,
    /// Recent-window length in days, matching the supplied VBT policy.
    pub window_days: u32,
    /// All-history calibration.
    pub full: VbtFrameOut,
}

/// One per-lift, per-rep-count velocity target and its provenance.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VbtTargetOut {
    pub exercise_id: String,
    pub scope: String,
    pub rep_count: u32,
    pub rir_band: (u32, u32),
    pub velocity_median: Option<f64>,
    pub velocity_low: Option<f64>,
    pub velocity_high: Option<f64>,
    pub n_sets: u32,
    pub n_sessions: u32,
    pub velocity_mad: Option<f64>,
    pub vbt_family: Option<String>,
    pub source: String,
    pub method_version: String,
    pub velocity_slope: Option<f64>,
    pub velocity_intercept: Option<f64>,
    pub velocity_rir_coef: Option<f64>,
    pub velocity_residual_mad: Option<f64>,
    pub load_min: Option<f64>,
    pub load_max: Option<f64>,
    pub fit_method: String,
    pub velocity_rep_coef: Option<f64>,
    pub reps_min: Option<u32>,
    pub reps_max: Option<u32>,
    pub velocity_r2: Option<f64>,
    pub fit_quality: Option<String>,
    pub median_rir_matched: bool,
    pub window_start: Option<String>,
}

/// Calibration parameters, matching the Python object's `as_dict` keys.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VbtParamsOut {
    pub k: f64,
    pub min_relative_spread: f64,
    pub reps_min: u32,
    pub reps_max: u32,
    pub min_sets_lift: u32,
    pub min_sessions_lift: u32,
    pub min_sets_family: u32,
    pub min_load_fraction: f64,
    pub min_distinct_loads: u32,
    pub min_load_span: f64,
    pub min_distinct_reps: u32,
    pub fit_rir_low: u32,
    pub fit_rir_high: u32,
    pub outlier_k: f64,
    pub outlier_min_group: u32,
    pub outlier_passes: u32,
    pub pooled_min_sets_per_rep: u32,
}

/// Why one lift/rep group produced no target.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct VbtNoteOut {
    pub exercise_id: String,
    pub rep_count: u32,
    pub sets: u32,
    pub sessions: u32,
    pub distinct_loads: u32,
    pub needs_sets: u32,
    pub needs_sessions: u32,
    pub reason: String,
}

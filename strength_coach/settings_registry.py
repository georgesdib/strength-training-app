"""7a settings registry: definitions plus a read-only config snapshot.

This is the contract layer, not the profile store. Most values still come from the existing
YAML files; profile-backed settings are defined here and their defaults come from the committed
`config/settings-defaults.v1.yaml`, with user overrides held in the append-only settings profile.
Typed keys, classes, sources and ranges let the feature loaders and the profile editor share one
schema.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from strength_coach.domain.load_adjustment import LoadAdjustmentConfig
from strength_coach.features import continuity_calibration as continuity_feature
from strength_coach.features import fatigue_fitness as fatigue_feature
from strength_coach.features.deload import DeloadConfig
from strength_coach.features.e1rm_decay import DecayConfig
from strength_coach.features.injury_signal import InjuryConfig
from strength_coach.features.recovery_guard import RecoveryGuardConfig
from strength_coach.features.volume import VolumeConfig
from strength_coach.prescribe import schemes as schemes_mod
from strength_coach.prescribe import undulation as undulation_mod
from strength_coach.prescribe import warmup as warmup_feature
from strength_coach.prescribe.config import Thresholds
from strength_coach.utils import config_io, paths, yaml_files

# Derived from the canonical landmark table so a new managed group (for example
# hip_extension) appears in the Settings/API without a second hard-coded list.
LANDMARK_GROUPS = tuple((VolumeConfig.load().landmarks or {}).keys())
CLASSES = ("prescription_policy", "guarded_safety", "display")
PROFILE_DEFAULTS_SOURCE = "settings-defaults.v1.yaml"


def _read_profile_defaults() -> dict[str, Any]:
    """Read the committed defaults for profile-backed settings.

    The repository intentionally keeps these defaults in YAML rather than literals in the
    registry; a profile stores only overrides and inherits the values here.
    """
    raw, _source = config_io.load_yaml("settings_defaults")
    if not isinstance(raw, Mapping):
        raise ValueError("settings-defaults.v1.yaml must be a mapping")
    if str(raw.get("schema_version")) != "1.0.0":
        raise ValueError("settings-defaults.v1.yaml must declare schema_version 1.0.0")
    defaults = raw.get("defaults")
    if not isinstance(defaults, Mapping) or not defaults:
        raise ValueError("settings-defaults.v1.yaml must contain a non-empty defaults mapping")
    return dict(defaults)


_PROFILE_DEFAULTS = _read_profile_defaults()


def _profile_default(key: str) -> Any:
    return _PROFILE_DEFAULTS[key]


@dataclass(frozen=True)
class SettingDefinition:
    """Metadata and validation rules for one configurable application setting."""

    key: str
    group: str
    label: str
    kind: str
    default: Any
    source: str
    classification: str
    description: str
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()

    def validate(self, value: Any) -> None:
        if self.kind == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"{self.key} must be a boolean")
            return
        if self.kind == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"{self.key} must be an integer")
        elif self.kind == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{self.key} must be a number")
        elif self.kind == "str":
            if not isinstance(value, str):
                raise ValueError(f"{self.key} must be a string")
            if self.choices and value not in self.choices:
                raise ValueError(f"{self.key} must be one of {self.choices}")
            return
        elif self.kind == "table":
            if not isinstance(value, dict):
                raise ValueError(f"{self.key} must be a table")
            return
        elif self.kind == "list":
            if not isinstance(value, list):
                raise ValueError(f"{self.key} must be a list")
            return
        else:
            raise ValueError(f"{self.key} has unknown kind {self.kind!r}")
        if self.minimum is not None and float(value) < self.minimum:
            raise ValueError(f"{self.key} must be >= {self.minimum:g}")
        if self.maximum is not None and float(value) > self.maximum:
            raise ValueError(f"{self.key} must be <= {self.maximum:g}")


def _d(key, group, label, kind, default, source, classification, description, **kwargs):
    return SettingDefinition(
        key=key, group=group, label=label, kind=kind, default=default, source=source,
        classification=classification, description=description, **kwargs,
    )


def _load_adjustment_values(config: LoadAdjustmentConfig) -> dict[str, Any]:
    """Flatten the thresholds `load_adjustment` block to registry keys.

    One flattening for the definition defaults and the snapshot, so
    the two cannot drift; every value comes from the YAML loader
    (`LoadAdjustmentConfig`), never a literal here.
    """
    return {
        "load_adjustment.factor_bands": [
            {
                "min_score": float(band.min_score),
                "factor": float(band.factor),
                "rir_bump": int(band.rir_bump),
            }
            for band in config.factor_bands
        ],
        "load_adjustment.rir_cap": int(config.rir_cap),
        "load_adjustment.lift.weights.e1rm": float(config.lift_weights["e1rm"]),
        "load_adjustment.lift.weights.rir": float(config.lift_weights["rir"]),
        "load_adjustment.lift.weights.vbt": float(config.lift_weights["vbt"]),
        "load_adjustment.lift.rir_reference": float(config.lift_rir_reference),
        "load_adjustment.lift.e1rm_tolerance": float(config.lift_e1rm_tolerance),
        "load_adjustment.lift.velocity_tolerance": float(
            config.lift_velocity_tolerance
        ),
        "load_adjustment.lift.prior_window_days": int(config.lift_prior_window_days),
        "load_adjustment.lift.trigger_threshold": float(
            config.lift_trigger_threshold
        ),
        "load_adjustment.lift.corroborating": list(config.lift_corroborating),
    }


def _injury_values(config: InjuryConfig) -> dict[str, Any]:
    """Flatten injuries policy to registry keys, fail-fast.

    `None` values mark the missing-file empty config; registering a
    literal fallback would invent policy, so a missing value fails
    while the definitions/snapshot are built (issue #96, #98 PR 2).
    The structural keys (flare boundary, back-flare region) are
    profile-overridable from the web UI at the owner's request; YAML
    remains the default source. Ceiling values reach both prescription
    paths; the flare boundary and back-flare region overrides are
    Rust-core-only (flag-off Python keeps the YAML boundary and low_back
    semantics). The generic ceiling skips the effective back-flare
    region; no independent exclusion list exists.
    """
    if config.ceiling_direct is None or config.ceiling_indirect is None:
        raise ValueError(
            "injuries config missing required key: load_ceiling.direct/indirect"
        )
    if config.flare_mild_max_level is None or config.flare_full_min_level is None:
        raise ValueError(
            "injuries config missing required key: "
            "flare_severity.mild_max_level/full_min_level"
        )
    if config.back_flare_region is None:
        raise ValueError(
            "injuries config must mark exactly one region policy.back_flare"
        )
    return {
        "injuries.load_ceiling.direct": float(config.ceiling_direct),
        "injuries.load_ceiling.indirect": float(config.ceiling_indirect),
        "injuries.flare_severity.mild_max_level": int(
            config.flare_mild_max_level
        ),
        "injuries.flare_severity.full_min_level": int(
            config.flare_full_min_level
        ),
        "injuries.policy.back_flare_region": str(config.back_flare_region),
    }


def _definitions() -> tuple[SettingDefinition, ...]:
    """Return the declarative registry of every editable setting.

    Each entry names its key, UI group, type, default, owning config file and guard class.
    The order is the UI order. This is a data table, deliberately not split: a reader can
    scan every key and its default in one place, and the guard class is what prevents an
    unsafe category from being edited freely.

    Deload-prescription, MRV-cap and landmark defaults derive from
    their YAML documents (issue #96 owner audit): no literal default
    remains for those keys, and a missing YAML key fails fast while
    the definitions are built.
    """
    deload = DeloadConfig.load()
    volume = VolumeConfig.load()
    # Load-adjustment + injury-ceiling defaults derive from their YAML
    # loaders (issue #96 PR A keys, registered for the settings panel):
    # no literal default, and a missing YAML key fails fast here.
    load_adjustment = _load_adjustment_values(LoadAdjustmentConfig.load())
    # e1RM rep-cap defaults derive from the thresholds YAML loader:
    # no literal default, a missing key fails fast here.
    thresholds_defaults = Thresholds.load()
    injury_config = InjuryConfig.load()
    injury_ceiling = _injury_values(injury_config)
    items = [
        _d("undulation.enabled", "DUP", "DUP enabled", "bool", True,
           "templates/undulation.v1.yaml", "prescription_policy",
           "Use the weekly rep-scheme cycle."),
        _d("undulation.cycle_weeks", "DUP", "DUP cycle weeks", "int", 4,
           "templates/undulation.v1.yaml", "prescription_policy",
           "Length of the weekly cycle.", minimum=1, maximum=12),
        _d("undulation.weeks", "DUP", "DUP scheme table", "table", {},
           "templates/undulation.v1.yaml", "prescription_policy",
           "Weekly scheme assignment data."),
        _d("undulation.maximal_hinge_allowed", "DUP", "Allow maximal hinge",
           "bool", False, "templates/schemes.v1.yaml", "prescription_policy",
           "Allow the maximal scheme on hinge lifts; default keeps the back-history exclusion."),
        _d("spinal.override", "Spinal", "Spinal cap, costs and band factors", "table", {},
           "rules/programme.v1.yaml", "guarded_safety",
           "Guarded weekly cap, per-exercise costs and set/intensity band factors for PRG-SPINE-001 (scaled spinal unit). The deload trigger reads this cap on the Rust resolver only; flag-off deload evaluation uses the rule-document cap."),
        _d("cardio.max_hr_bpm", "Cardio", "Maximum heart rate (HRmax)", "int", _profile_default("cardio.max_hr_bpm"),
           "settings-defaults.v1.yaml", "display",
           "Athlete maximum used as the denominator for percent-HRmax classification; 200 is the "
           "observed default. Changing it reclassifies existing cardio history.",
           minimum=120, maximum=250),
        # Every deload default derives from deload.v1.yaml (issue #125): the
        # document is required policy, fail-fast, with no literal default here.
        _d("deload.enabled", "Deload", "Deload enabled", "bool", bool(deload.enabled),
           "deload.v1.yaml", "prescription_policy",
           "Master deload switch. Off: no scheduled, spinal or local deload is "
           "derived or suggested in either prescription path."),
        _d("deload.scheduled.enabled", "Deload", "Scheduled deload", "bool",
           bool(deload.scheduled_enabled),
           "deload.v1.yaml", "prescription_policy",
           "Use the block-week schedule. The schedule always anchors on the "
           "declared block start; there is no anchor-free schedule."),
        _d("deload.scheduled.every_weeks", "Deload", "Scheduled every weeks", "int",
           int(deload.every_weeks),
           "deload.v1.yaml", "prescription_policy", "Scheduled deload interval.",
           minimum=1, maximum=52),
        _d("deload.reactive.enabled", "Deload", "Reactive deload", "bool",
           bool(deload.reactive_enabled),
           "deload.v1.yaml", "prescription_policy",
           "Use reactive triggers (spinal overload and local region flares)."),
        _d("deload.reactive.consecutive_weeks", "Deload", "Reactive weeks", "int",
           int(deload.reactive_weeks),
           "deload.v1.yaml", "prescription_policy",
           "Consecutive over-cap weeks needed for a reactive deload.",
           minimum=1, maximum=8),
        _d("deload.reactive.consecutive_flares", "Deload", "Reactive flares", "int",
           int(deload.reactive_flares),
           "deload.v1.yaml", "prescription_policy",
           "Consecutive flares needed for a reactive deload.",
           minimum=1, maximum=8),
        _d("deload.reactive.local.enabled", "Deload", "Local reactive deload", "bool",
           bool(deload.local_enabled),
           "deload.v1.yaml", "prescription_policy",
           "Use the region-scoped local trigger. Off: only the spinal reactive "
           "trigger and the schedule can deload."),
        _d("deload.reactive.local.scope", "Deload", "Local deload scope", "str",
           str(deload.local_scope),
           "deload.v1.yaml", "prescription_policy",
           "attributed narrows a local deload to the lift(s) named on the "
           "qualifying flare readings when usable; mapped always uses the "
           "region map. A region with attribution scope off keeps the map "
           "either way.",
           choices=("attributed", "mapped")),
        _d("deload.reactive.local.lookback_days", "Deload", "Local lookback days",
           "int", int(deload.local_lookback_days),
           "deload.v1.yaml", "prescription_policy",
           "How far back a flaring exposure still counts toward a local deload.",
           minimum=1, maximum=90),
        _d("deload.reactive.local.scope_confidences", "Deload",
           "Attribution scope confidences", "list",
           list(deload.local_scope_confidences),
           "deload.v1.yaml", "prescription_policy",
           "JSON list of attribution confidences (possible, likely, strong) "
           "that may narrow a local deload to the named lift. Narrowing needs "
           "the lift in the region map and fresh evidence as well."),
        _d("deload.prescription.set_reduction", "Deload", "Set reduction", "int", int(deload.set_reduction),
           "deload.v1.yaml", "prescription_policy", "Sets removed per item on deload.",
           minimum=0, maximum=4),
        _d("deload.prescription.minimum_sets_per_item", "Deload", "Minimum sets", "int", int(deload.minimum_sets),
           "deload.v1.yaml", "prescription_policy", "Deload set floor.",
           minimum=1, maximum=8),
        _d("deload.prescription.include_essential", "Deload", "Include essential", "bool", bool(deload.include_essential),
           "deload.v1.yaml", "prescription_policy", "Apply deload sets to main lifts."),
        _d("deload.prescription.load_multiplier", "Deload", "Load multiplier", "float", float(deload.load_multiplier),
           "deload.v1.yaml", "prescription_policy", "Deload load factor.",
           minimum=0.5, maximum=1.0),
        _d("deload.prescription.rir_add", "Deload", "RIR add", "int", int(deload.rir_add),
           "deload.v1.yaml", "prescription_policy", "RIR added on deload.",
           minimum=0, maximum=5),
        _d("deload.prescription.primary_rir_cap", "Deload", "Primary RIR cap", "int", int(deload.primary_rir_cap),
           "deload.v1.yaml", "prescription_policy",
           "Primary-compound RIR ceiling after the deload add.",
           minimum=0, maximum=10),
        _d("volume.apply_mrv_cap", "Volume", "Apply MRV cap", "bool", bool(volume.apply_mrv_cap),
           "volume.v1.yaml", "guarded_safety", "Trim accessories above MRV. Used by both Python and Rust paths."),
        _d("volume.ledger.coverage", "Volume", "Ledger coverage", "str", "unknown",
           "volume.v1.yaml", "prescription_policy",
           "unknown = observed-week denominator; complete = zero-fill a missing week. "
           "Used by both Python and Rust paths.",
           choices=("unknown", "complete")),
        _d("volume.ledger.set_accounting", "Volume", "Set accounting", "str", "hard",
           "volume.v1.yaml", "prescription_policy",
           "hard = raw working sets; effective = direct 1 plus configured indirect 0.25. "
           "Used by both Python and Rust paths.",
           choices=("hard", "effective")),
        _d("volume.under_mev.enabled", "Volume", "Under-MEV progression", "bool", True,
           "volume.v1.yaml", "prescription_policy", "Add a set after persistent under-MEV. Used by both Python and Rust paths."),
        _d("volume.under_mev.weeks", "Volume", "Under-MEV weeks", "int", 3,
           "volume.v1.yaml", "prescription_policy", "Weeks below MEV before adding. Used by both Python and Rust paths.",
           minimum=1, maximum=12),
        _d("volume.under_mev.add_sets", "Volume", "Under-MEV add sets", "int", 1,
           "volume.v1.yaml", "prescription_policy", "Sets added per under-MEV group. Used by both Python and Rust paths.",
           minimum=1, maximum=4),
        _d("volume.top_up.allow_main_top_up", "Volume", "Top-up main lift", "bool", True,
           "volume.v1.yaml", "prescription_policy",
           "Allow under-MEV and weekly-budget top-up to add to a main lift when no "
           "accessory is available; accessory items are preferred. Shared: Python applies "
           "it to under-MEV and the weekly budget; Rust applies it to under-MEV only "
           "(Rust drops the weekly budget)."),
        _d("e1rm.window_days", "e1RM", "e1RM window days", "int", 84,
           "thresholds.v1.yaml", "prescription_policy", "Look-back for usable sets.",
           minimum=7, maximum=365),
        _d("e1rm.source", "e1RM", "e1RM source", "str", "median",
           "thresholds.v1.yaml", "prescription_policy", "Estimator used for the load.",
           choices=("best_usable", "median", "most_recent")),
        _d("e1rm.robust_window_days", "e1RM", "Robust window days", "int", 28,
           "thresholds.v1.yaml", "prescription_policy", "Median window.",
           minimum=7, maximum=365),
        _d("e1rm.max_reliable_reps", "e1RM", "e1RM reliable rep cap", "int",
           thresholds_defaults.e1rm_max_reliable_reps,
           "thresholds.v1.yaml", "prescription_policy",
           "Highest reps whose set e1RM is full quality; beyond it the "
           "estimate is marked degraded. Used by both Python and Rust paths.",
           minimum=1, maximum=50),
        _d("e1rm.max_usable_reps", "e1RM", "e1RM usable rep cap", "int",
           thresholds_defaults.e1rm_max_usable_reps,
           "thresholds.v1.yaml", "prescription_policy",
           "Highest reps a set e1RM accepts at all; a higher-rep set is not "
           "a strength measurement. Must be at least the reliable cap. "
           "Used by both Python and Rust paths.",
           minimum=1, maximum=100),
        _d("e1rm.plausibility.enabled", "e1RM", "Plausibility advisory", "bool", True,
           "thresholds.v1.yaml", "display", "Show the e1RM plausibility warning."),
        _d("e1rm.plausibility.reference_days", "e1RM", "Plausibility window", "int", 28,
           "thresholds.v1.yaml", "display", "Reference window.",
           minimum=7, maximum=365),
        _d("e1rm.plausibility.min_sets", "e1RM", "Plausibility min sets", "int", 3,
           "thresholds.v1.yaml", "display", "Minimum reference sets.",
           minimum=1, maximum=20),
        _d("e1rm.plausibility.max_above_reference", "e1RM", "Plausibility bound", "float", 0.05,
           "thresholds.v1.yaml", "display", "Maximum plausible excess.",
           minimum=0.0, maximum=1.0),
        _d("e1rm.decay.apply", "e1RM", "e1RM decay", "bool", True,
           "e1rm-decay.v1.yaml", "prescription_policy", "Apply age decay."),
        _d("e1rm.decay.grace_days", "e1RM", "Decay grace days", "int", 21,
           "e1rm-decay.v1.yaml", "prescription_policy", "Age before decay.",
           minimum=0, maximum=180),
        _d("e1rm.decay.weekly_decay", "e1RM", "Weekly decay", "float", 0.01,
           "e1rm-decay.v1.yaml", "prescription_policy", "Fraction lost per week.",
           minimum=0.0, maximum=0.5),
        _d("e1rm.decay.max_decay", "e1RM", "Maximum decay", "float", 0.10,
           "e1rm-decay.v1.yaml", "prescription_policy", "Decay ceiling.",
           minimum=0.0, maximum=0.5),
        # Injury ceiling + per-lift load adjustment (issue #96 PR A).
        # The ceiling values and factor bands decide how hard a
        # flaring region cuts a load, so they are guarded safety;
        # the per-lift prior weights/threshold are prescription
        # policy. Defaults above derive from injuries.v1.yaml /
        # thresholds.v1.yaml via their loaders; the load-ceiling and
        # load-adjustment overrides reach both prescription paths
        # through settings_profile.
        _d("injuries.load_ceiling.direct", "Load adjustment",
           "Injury ceiling: direct link", "float",
           injury_ceiling["injuries.load_ceiling.direct"],
           "injuries.v1.yaml", "guarded_safety",
           "Load fraction kept for a lift that directly loads an "
           "actively flaring region. The back-flare region is skipped "
           "because MOD-BACK-001 owns its response.",
           minimum=0.1, maximum=1.0),
        _d("injuries.load_ceiling.indirect", "Load adjustment",
           "Injury ceiling: indirect link", "float",
           injury_ceiling["injuries.load_ceiling.indirect"],
           "injuries.v1.yaml", "guarded_safety",
           "Load fraction kept for a lift that indirectly loads an "
           "actively flaring region. The back-flare region is skipped "
           "because MOD-BACK-001 owns its response.",
           minimum=0.1, maximum=1.0),
        _d("injuries.flare_severity.mild_max_level", "Injuries",
           "Mild flare maximum level", "int",
           injury_ceiling["injuries.flare_severity.mild_max_level"],
           "injuries.v1.yaml", "guarded_safety",
           "Highest symptom level (0-3 scale) still treated as a mild "
           "flare: effort hold and direct links excluded. Must sit "
           "immediately below the full-flare minimum with no gap; "
           "changing it redefines what a recorded level means. "
           "Applied by the Rust resolver path only; flag-off Python "
           "uses the YAML value.",
           minimum=1, maximum=2),
        _d("injuries.flare_severity.full_min_level", "Injuries",
           "Full flare minimum level", "int",
           injury_ceiling["injuries.flare_severity.full_min_level"],
           "injuries.v1.yaml", "guarded_safety",
           "Lowest symptom level (0-3 scale) treated as a full flare: "
           "load/RIR response and every linked lift excluded. Must be "
           "exactly one above the mild maximum. Applied by the Rust "
           "resolver path only; flag-off Python uses the YAML value.",
           minimum=2, maximum=3),
        _d("injuries.policy.back_flare_region", "Injuries",
           "Back-flare region", "str",
           injury_ceiling["injuries.policy.back_flare_region"],
           "injuries.v1.yaml", "guarded_safety",
           "The one region whose readings drive the back-flare "
           "effort hold and erector dose ceiling (MOD-BACK-001, "
           "policy.back_flare in YAML). Exactly one region carries "
           "it; choosing another moves the whole stage in the Rust "
           "resolver. Flag-off Python keeps its low_back behavior.",
           choices=tuple(injury_config.regions)),
        _d("load_adjustment.factor_bands", "Load adjustment",
           "Ceiling factor bands", "list",
           load_adjustment["load_adjustment.factor_bands"],
           "thresholds.v1.yaml", "guarded_safety",
           "JSON list of {min_score, factor, rir_bump} bands, "
           "strictly descending by min_score and downward-only; the "
           "first band the ceiling score reaches sets the factor."),
        _d("load_adjustment.rir_cap", "Load adjustment",
           "Adjustment RIR cap", "int",
           load_adjustment["load_adjustment.rir_cap"],
           "thresholds.v1.yaml", "prescription_policy",
           "RIR target ceiling after an adjustment bump.",
           minimum=0, maximum=5),
        _d("load_adjustment.lift.weights.e1rm", "Load adjustment",
           "Per-lift weight: e1RM", "float",
           load_adjustment["load_adjustment.lift.weights.e1rm"],
           "thresholds.v1.yaml", "prescription_policy",
           "Relative weight of the e1RM-trend component.",
           minimum=0.0, maximum=1.0),
        _d("load_adjustment.lift.weights.rir", "Load adjustment",
           "Per-lift weight: RIR", "float",
           load_adjustment["load_adjustment.lift.weights.rir"],
           "thresholds.v1.yaml", "prescription_policy",
           "Relative weight of the last-session RIR component.",
           minimum=0.0, maximum=1.0),
        _d("load_adjustment.lift.weights.vbt", "Load adjustment",
           "Per-lift weight: VBT", "float",
           load_adjustment["load_adjustment.lift.weights.vbt"],
           "thresholds.v1.yaml", "prescription_policy",
           "Relative weight of the velocity component.",
           minimum=0.0, maximum=1.0),
        _d("load_adjustment.lift.rir_reference", "Load adjustment",
           "Per-lift RIR reference", "float",
           load_adjustment["load_adjustment.lift.rir_reference"],
           "thresholds.v1.yaml", "prescription_policy",
           "Neutral last-session mean RIR for the RIR component.",
           minimum=0.0, maximum=5.0),
        _d("load_adjustment.lift.e1rm_tolerance", "Load adjustment",
           "Per-lift e1RM tolerance", "float",
           load_adjustment["load_adjustment.lift.e1rm_tolerance"],
           "thresholds.v1.yaml", "prescription_policy",
           "e1RM ratio deviation that maps to the full component range.",
           minimum=0.01, maximum=1.0),
        _d("load_adjustment.lift.velocity_tolerance", "Load adjustment",
           "Per-lift velocity tolerance", "float",
           load_adjustment["load_adjustment.lift.velocity_tolerance"],
           "thresholds.v1.yaml", "prescription_policy",
           "Velocity ratio deviation that maps to the full component range.",
           minimum=0.01, maximum=1.0),
        _d("load_adjustment.lift.prior_window_days", "Load adjustment",
           "Per-lift prior window days", "int",
           load_adjustment["load_adjustment.lift.prior_window_days"],
           "thresholds.v1.yaml", "prescription_policy",
           "Prior e1RM baseline window before the last session.",
           minimum=1, maximum=365),
        _d("load_adjustment.lift.trigger_threshold", "Load adjustment",
           "Per-lift trigger threshold", "float",
           load_adjustment["load_adjustment.lift.trigger_threshold"],
           "thresholds.v1.yaml", "prescription_policy",
           "Signed adjustment at or below this steps one band down.",
           minimum=-0.5, maximum=0.0),
        _d("load_adjustment.lift.corroborating", "Load adjustment",
           "Per-lift corroborating components", "list",
           load_adjustment["load_adjustment.lift.corroborating"],
           "thresholds.v1.yaml", "prescription_policy",
           "JSON list of components (e1rm, rir, vbt) of which at "
           "least one must be present for the adjustment to trigger."),
        _d("vbt.window_days", "VBT", "Recency window days", "int", _profile_default("vbt.window_days"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Calibration window; a sparse lift falls back to full history.",
           minimum=7, maximum=365),
        _d("vbt.min_sets_lift", "VBT", "Minimum lift sets", "int", _profile_default("vbt.min_sets_lift"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Clean sets required for a lift-level target.", minimum=1, maximum=100),
        _d("vbt.min_sessions_lift", "VBT", "Minimum lift sessions", "int",
           _profile_default("vbt.min_sessions_lift"), "settings-defaults.v1.yaml",
           "prescription_policy", "Sessions required for a lift-level target.",
           minimum=1, maximum=50),
        _d("vbt.min_sets_family", "VBT", "Minimum family sets", "int",
           _profile_default("vbt.min_sets_family"), "settings-defaults.v1.yaml",
           "prescription_policy", "Sets required for a family-level target.",
           minimum=1, maximum=200),
        _d("vbt.min_distinct_loads", "VBT", "Minimum distinct loads", "int",
           _profile_default("vbt.min_distinct_loads"), "settings-defaults.v1.yaml",
           "prescription_policy", "Distinct loads required for a fitted line.",
           minimum=1, maximum=20),
        _d("vbt.min_load_span", "VBT", "Minimum load span", "float",
           _profile_default("vbt.min_load_span"), "settings-defaults.v1.yaml",
           "prescription_policy", "Fraction of the heaviest load the line must span.",
           minimum=0.0, maximum=1.0),
        _d("vbt.min_load_fraction", "VBT", "Minimum load fraction", "float",
           _profile_default("vbt.min_load_fraction"), "settings-defaults.v1.yaml",
           "prescription_policy", "Set must be at least this fraction of the estimated max.",
           minimum=0.0, maximum=1.0),
        _d("vbt.load_extrapolation_fraction", "VBT", "Load extrapolation zone", "float",
           _profile_default("vbt.load_extrapolation_fraction"), "settings-defaults.v1.yaml",
           "display", "Fraction beyond the fitted load range that stays comparable.",
           minimum=0.0, maximum=0.5),
        _d("vbt.load_median_fallback_fraction", "VBT", "Median fallback zone", "float",
           _profile_default("vbt.load_median_fallback_fraction"),
           "settings-defaults.v1.yaml", "display",
           "Fraction beyond the fitted range that uses the rep-count median band.",
           minimum=0.0, maximum=1.0),
        _d("vbt.max_extrapolated_band_mps", "VBT", "Extrapolation band cap", "float",
           _profile_default("vbt.max_extrapolated_band_mps"), "settings-defaults.v1.yaml",
           "display", "Maximum widened half-band for a load extrapolation.",
           minimum=0.01, maximum=1.0),
        _d("vbt.interpolated_rir_high", "VBT", "Interpolated RIR ceiling", "int",
           _profile_default("vbt.interpolated_rir_high"), "settings-defaults.v1.yaml",
           "display", "Highest RIR a fitted target may interpolate.",
           minimum=0, maximum=6),
        _d("vbt.reps_min", "VBT", "Calibration reps minimum", "int",
           _profile_default("vbt.reps_min"), "settings-defaults.v1.yaml",
           "prescription_policy",
           "Shortest set (reps) that may calibrate a velocity target; "
           "also bounds the core's per-lift VBT component.",
           minimum=1, maximum=20),
        _d("vbt.reps_max", "VBT", "Calibration reps maximum", "int",
           _profile_default("vbt.reps_max"), "settings-defaults.v1.yaml",
           "prescription_policy",
           "Longest set (reps) that may calibrate a velocity target: "
           "velocity targets are only meaningful for short sets.",
           minimum=1, maximum=30),
        _d("vbt.fit_rir_low", "VBT", "Calibration fit RIR low", "int",
           _profile_default("vbt.fit_rir_low"), "settings-defaults.v1.yaml",
           "prescription_policy",
           "Lowest RIR a set may carry and still calibrate. The fit band "
           "is wider than the 2-3 target band because the fit carries RIR.",
           minimum=0, maximum=5),
        _d("vbt.fit_rir_high", "VBT", "Calibration fit RIR high", "int",
           _profile_default("vbt.fit_rir_high"), "settings-defaults.v1.yaml",
           "prescription_policy",
           "Highest RIR a set may carry and still calibrate.",
           minimum=0, maximum=5),
        _d("vbt.outlier_k", "VBT", "Velocity outlier width", "float",
           _profile_default("vbt.outlier_k"), "settings-defaults.v1.yaml",
           "prescription_policy",
           "A set whose velocity is more than this many scaled MADs from "
           "its lift/rep group centre is dropped as a device glitch.",
           minimum=0.5, maximum=20.0),
        _d("vbt.outlier_min_group", "VBT", "Velocity outlier group floor", "int",
           _profile_default("vbt.outlier_min_group"), "settings-defaults.v1.yaml",
           "prescription_policy",
           "Lift/rep groups smaller than this keep every set: too few to "
           "judge an outlier against.",
           minimum=1, maximum=50),
        _d("vbt.outlier_passes", "VBT", "Velocity outlier passes", "int",
           _profile_default("vbt.outlier_passes"), "settings-defaults.v1.yaml",
           "prescription_policy",
           "Iterative outlier-rejection passes (0 disables rejection).",
           minimum=0, maximum=10),
        _d("vbt.pooled_min_sets_per_rep", "VBT", "Pooled fit sets per rep count", "int",
           _profile_default("vbt.pooled_min_sets_per_rep"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Sets a rep count needs before the pooled load-velocity fit "
           "uses it to estimate the rep effect.",
           minimum=1, maximum=50),
        _d("vbt.unreliable_exercises", "VBT", "Lifts without velocity targets", "list",
           _profile_default("vbt.unreliable_exercises"), "settings-defaults.v1.yaml",
           "prescription_policy",
           "JSON list of exercise ids that never get a velocity target."),
        _d("vbt.min_distinct_reps", "VBT", "Pooled fit rep counts", "int",
           _profile_default("vbt.min_distinct_reps"), "settings-defaults.v1.yaml",
           "prescription_policy",
           "Distinct rep counts the pooled fit needs to estimate the "
           "rep term (never fewer than two in the fit itself).",
           minimum=1, maximum=10),
        _d("continuity.enabled", "Continuity", "Continuity calibration", "bool", True,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Master switch for calibrated return factors."),
        _d("continuity.apply", "Continuity", "Apply calibrated factor", "bool", True,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Use calibration; false keeps it report-only."),
        _d("continuity.min_returns_per_band", "Continuity", "Min returns/band", "int", 5,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Returns per continuity band.", minimum=1, maximum=100),
        _d("continuity.min_total_returns", "Continuity", "Min total returns", "int", 12,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Total returns required.", minimum=1, maximum=500),
        _d("continuity.max_gap_days", "Continuity", "Max gap days", "int", 365,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Longest usable return gap.", minimum=1, maximum=3650),
        _d("continuity.min_ratio", "Continuity", "Min ratio", "float", 0.50,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Reject implausibly low returns.", minimum=0.0, maximum=1.0),
        _d("continuity.max_ratio", "Continuity", "Max ratio", "float", 1.50,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Reject implausibly high returns.", minimum=1.0, maximum=3.0),
        _d("continuity.bootstrap_samples", "Continuity", "Bootstrap samples", "int", 1000,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Bootstrap draws.", minimum=100, maximum=20000),
        _d("continuity.confidence", "Continuity", "Confidence", "float", 0.95,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Confidence level.", minimum=0.5, maximum=0.999),
        _d("continuity.max_ci_width", "Continuity", "Max CI width", "float", 0.15,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Maximum usable interval.", minimum=0.0, maximum=1.0),
        _d("continuity.factor_floor", "Continuity", "Factor floor", "float", 0.85,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Lowest calibrated factor.", minimum=0.0, maximum=1.0),
        _d("continuity.allow_relax_fixed", "Continuity", "Allow relax fixed", "bool", False,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Allow calibration to relax the fixed reduction."),
        _d("continuity.seed", "Continuity", "Seed", "int", 20261020,
           "continuity-calibration.v1.yaml", "prescription_policy",
           "Deterministic bootstrap seed.", minimum=0, maximum=2147483647),
        _d("fatigue.enabled", "Fatigue", "Fatigue-fitness shadow", "bool", True,
           "fatigue-fitness.v1.yaml", "display", "Enable the shadow model/reports."),
        _d("fatigue.fitness_half_life_days", "Fatigue", "Fitness half-life", "float", 42.0,
           "fatigue-fitness.v1.yaml", "display", "Fitness decay half-life.",
           minimum=1.0, maximum=365.0),
        _d("fatigue.fatigue_half_life_days", "Fatigue", "Fatigue half-life", "float", 4.0,
           "fatigue-fitness.v1.yaml", "display", "Fatigue decay half-life.",
           minimum=0.5, maximum=60.0),
        _d("fatigue.min_observations", "Fatigue", "Min observations", "int", 8,
           "fatigue-fitness.v1.yaml", "display", "Minimum observations.",
           minimum=1, maximum=500),
        _d("fatigue.min_span_days", "Fatigue", "Min span days", "int", 28,
           "fatigue-fitness.v1.yaml", "display", "Minimum time span.",
           minimum=1, maximum=3650),
        _d("fatigue.min_r2", "Fatigue", "Min R2", "float", 0.30,
           "fatigue-fitness.v1.yaml", "display", "Minimum fit quality.",
           minimum=0.0, maximum=1.0),
        _d("fatigue.max_condition", "Fatigue", "Max condition", "float", 100000000.0,
           "fatigue-fitness.v1.yaml", "display", "Condition-number ceiling.",
           minimum=1.0, maximum=1000000000.0),
        _d("fatigue.pooling_k", "Fatigue", "Pooling k", "float", 10.0,
           "fatigue-fitness.v1.yaml", "display", "Partial-pooling strength.",
           minimum=0.0, maximum=1000.0),
        _d("warmup.enabled", "Warmup", "Warmup ramp", "bool", True,
           "warmup.v1.yaml", "prescription_policy", "Attach ramp sets."),
        _d("warmup.percents", "Warmup", "Percents", "list", [],
           "warmup.v1.yaml", "prescription_policy", "Ramp percentages."),
        _d("warmup.reps", "Warmup", "Reps", "list", [],
           "warmup.v1.yaml", "prescription_policy", "Ramp reps."),
        _d("warmup.apply_to_essential", "Warmup", "Essential only", "bool", True,
           "warmup.v1.yaml", "prescription_policy", "Only main lifts get ramps."),
        _d("recovery_guard.override", "Recovery guard", "Guard windows", "table", {},
           "recovery-guard.v1.yaml", "guarded_safety",
           "Guarded lookback, symptom window and recovery windows."),
        # Resolver scalar tunables. Structural pools/patterns live in
        # config/template-resolver.v1.yaml; these values are append-only profile settings so a
        # change is effective-dated and auditable. The generator reads them when the flag is
        # enabled; the flag defaults on, while false preserves the fixed-template path.
        _d("resolver.enabled", "Resolver", "Dynamic session generation", "bool", _profile_default("resolver.enabled"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Enable the deterministic generator; off keeps the fixed templates."),
        _d("resolver.dwell.target", "Resolver", "Dwell target (done exposures)", "int", _profile_default("resolver.dwell.target"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Completed exposures of a lift in one cycle before its counter resets. "
           "See docs/technical/methodology/DWELL-AND-ROTATION.md.",
           minimum=1, maximum=52),
        _d("resolver.dwell.tau", "Resolver", "Dwell exposure scale (tau)", "float", _profile_default("resolver.dwell.tau"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Scale in f(c) = 1 - exp(-c / tau); larger values make the counter matter for "
           "longer. See docs/technical/methodology/DWELL-AND-ROTATION.md.",
           minimum=0.05, maximum=10.0),
        _d("resolver.dwell.probability", "Resolver", "Exploration probability per session", "float",
           _profile_default("resolver.dwell.probability"), "settings-defaults.v1.yaml", "prescription_policy",
           "Last-choice fold in the seeded dwell draw: the slot's last choice keeps "
           "1 - probability of its weight (0 = no fold, 1 = ranks last in its class "
           "but stays reachable). Both resolver paths. See "
           "docs/technical/methodology/DWELL-AND-ROTATION.md.",
           minimum=0.0, maximum=1.0),
        _d("resolver.dwell.exploration_floor", "Resolver", "Dwell exploration floor", "float",
           _profile_default("resolver.dwell.exploration_floor"), "settings-defaults.v1.yaml", "prescription_policy",
           "Weight floor in the seeded dwell draw on both resolver paths "
           "(weight = floor + f(count)); distinct from dwell probability "
           "(the last-choice fold).",
           minimum=0.0, maximum=1.0),
        _d("resolver.eligibility.auto_requires_can_do", "Resolver", "Require can_do", "bool", _profile_default("resolver.eligibility.auto_requires_can_do"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "true requires an explicit can_do=1 (unrated follows Unrated exercises); false "
           "(default) allows an unrated selection and start."),
        _d("resolver.eligibility.unrated_mode", "Resolver", "Unrated exercises", "str",
           _profile_default("resolver.eligibility.unrated_mode"), "settings-defaults.v1.yaml", "prescription_policy",
           "confirm suggests an unrated exercise and asks for a rating; exclude hides it.",
           choices=("confirm", "exclude")),
        _d("resolver.eligibility.will_do_blocks", "Resolver", "will_do blocks auto", "bool",
           _profile_default("resolver.eligibility.will_do_blocks"), "settings-defaults.v1.yaml", "prescription_policy",
           "will_do=0 is suggestion-only, not auto-selected."),
        _d("resolver.eligibility.feels_bad_blocks", "Resolver", "feels_bad blocks auto", "bool",
           _profile_default("resolver.eligibility.feels_bad_blocks"), "settings-defaults.v1.yaml", "prescription_policy",
           "feels_bad=1 is suggestion-only, not auto-selected."),
        _d("resolver.injury_preference.enabled", "Resolver", "Spare active injuries", "bool",
           _profile_default("resolver.injury_preference.enabled"), "settings-defaults.v1.yaml", "prescription_policy",
           "Penalise lifts that load an active region; soft only, never a hard exclusion or an "
           "injury boost. See docs/plans/INJURY-AWARE-SELECTION.md."),
        _d("resolver.full_evaluations", "Resolver", "Full evaluations (1–4)", "int", _profile_default("resolver.full_evaluations"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Whole number between 1 and 4. Beam finalists that get a complete prescription before "
           "the winner is chosen. Lowering it is faster and can change which exercises are "
           "prescribed; the evaluation budget in force is recorded on every prescription.",
           minimum=1, maximum=4),
        # Rust resolver (issue #80): its own section in the web UI. The
        # flag switches server-side generation to export -> Rust CLI ->
        # conversion; a Rust failure then fails the
        # prescribe with no Python fallback. The node budget caps
        # exhaustive search in the Rust core; the exporter reads it into
        # settings.node_budget.
        _d("rust_resolver.enabled", "Rust resolver", "Use Rust resolver", "bool",
           _profile_default("rust_resolver.enabled"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Generate prescriptions with the Rust resolver instead of the "
           "Python resolver, and derive the programme header's read-only "
           "deload state in the Rust core through the same one-shot CLI. "
           "If the Rust CLI is missing or stale, times out, returns "
           "invalid output or reports infeasible, the prescribe (or "
           "header) fails — there is no Python fallback."),
        _d("rust_resolver.node_budget", "Rust resolver", "Search node budget", "int",
           _profile_default("rust_resolver.node_budget"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Exhaustive-search nodes before the Rust resolver returns its "
           "best-so-far assignment (diagnostics flag when the budget "
           "binds). 250,000 from the P3 corpus: typical exhaustive counts "
           "219-223k, best-so-far matched the winner 7/7 at 200k.",
           minimum=1000, maximum=5000000),
        _d("rust_resolver.cli_path", "Rust resolver", "CLI path", "str",
           _profile_default("rust_resolver.cli_path"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Path to the resolver-cli binary (cargo build --release in "
           "rust/). A relative path resolves against the server working "
           "directory. The same binary serves the prescription and the "
           "read-only deload preview. Only read when the Rust resolver "
           "is enabled."),
        _d("rust_resolver.timeout_seconds", "Rust resolver", "CLI timeout (seconds)",
           "int", _profile_default("rust_resolver.timeout_seconds"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Hard bound on one Rust CLI run. A timeout fails the "
           "prescribe or header derivation; it never falls back to "
           "the Python resolver.",
           minimum=1, maximum=300),
        _d("rust_resolver.seed_override", "Resolver", "Resolver seed override (-1 = entropy)",
           "int", _profile_default("rust_resolver.seed_override"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Both resolver paths (key name is historical): -1 draws a fresh "
           "entropy seed per prescribe (stored in the prescription snapshot "
           "and reused on regeneration); any other value pins the seeded "
           "dwell ordering and assignment tie-breaks so the same inputs "
           "reproduce the same selection.",
           minimum=-1, maximum=9007199254740991),
        _d("resolver.top_set.mode", "Resolver", "Top-set intent", "str", _profile_default("resolver.top_set.mode"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "off builds straight sets; preferred accepts a straight-set fallback; required marks "
           "an unexpected fallback unsatisfied on a still-startable plan.",
           choices=("off", "preferred", "required")),
        _d("resolver.top_set.eligible", "Resolver", "Top-set eligible lift", "str",
           _profile_default("resolver.top_set.eligible"), "settings-defaults.v1.yaml", "prescription_policy",
           "MVP eligibility is the session primary main lift only.",
           choices=("session_main",)),
        _d("resolver.top_set.backoff_percent", "Resolver", "Back-off percent", "float", _profile_default("resolver.top_set.backoff_percent"),
           "settings-defaults.v1.yaml", "guarded_safety",
           "Back-off load as a fraction of the top-set load.",
           minimum=0.50, maximum=0.95),
        _d("resolver.top_set.protect_top_set", "Resolver", "Protect top set", "bool", _profile_default("resolver.top_set.protect_top_set"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Volume trim removes back-off sets first."),
        _d("resolver.top_set.fallback_above_rir", "Resolver", "Top-set RIR ceiling", "int", _profile_default("resolver.top_set.fallback_above_rir"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Ceiling for the top-set RIR. A one-step readiness drop is absorbed here and the "
           "back-offs take the raised RIR; a two-step drop still uses straight sets.",
           minimum=1, maximum=4),
        _d("resolver.top_set.max_absorbed_rir_bump", "Resolver", "Top-set absorbed RIR bump", "int",
           _profile_default("resolver.top_set.max_absorbed_rir_bump"), "settings-defaults.v1.yaml",
           "prescription_policy",
           "Largest injury/per-lift RIR bump a top set absorbs (DEC-RESOLVER-14); a larger bump "
           "withholds top-set structure. Supplied to both prescription paths, never compiled in.",
           minimum=0, maximum=5),
        _d("resolver.top_set.rir_by_main_scheme.maximal", "Resolver",
           "Top-set RIR: maximal", "int", _profile_default("resolver.top_set.rir_by_main_scheme.maximal"), "settings-defaults.v1.yaml", "guarded_safety",
           "Top-set RIR on a DUP maximal main scheme.", minimum=1, maximum=4),
        _d("resolver.top_set.rir_by_main_scheme.strength", "Resolver",
           "Top-set RIR: strength", "int", _profile_default("resolver.top_set.rir_by_main_scheme.strength"), "settings-defaults.v1.yaml", "guarded_safety",
           "Top-set RIR on a DUP strength main scheme.", minimum=1, maximum=4),
        _d("resolver.top_set.rir_by_main_scheme.off", "Resolver",
           "Top-set RIR: DUP off", "int", _profile_default("resolver.top_set.rir_by_main_scheme.off"), "settings-defaults.v1.yaml", "guarded_safety",
           "Top-set RIR when DUP is disabled or no block anchor exists.",
           minimum=1, maximum=4),
        _d("resolver.competition.override_enabled", "Resolver",
           "Competition RIR override", "bool", _profile_default("resolver.competition.override_enabled"), "settings-defaults.v1.yaml", "guarded_safety",
           "Use competition date for the top-set RIR peak/taper override."),
        _d("resolver.competition.peak_weeks", "Resolver", "Competition peak weeks", "int", _profile_default("resolver.competition.peak_weeks"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Weeks before competition when the base top-set RIR is 1.",
           minimum=0, maximum=12),
        _d("resolver.competition.taper_days", "Resolver", "Competition taper days", "int", _profile_default("resolver.competition.taper_days"),
           "settings-defaults.v1.yaml", "prescription_policy",
           "Days before competition with no top set.", minimum=0, maximum=28),
        _d("resolver.forecast.mode", "Resolver", "Forecast mode", "str", _profile_default("resolver.forecast.mode"),
           "settings-defaults.v1.yaml", "display",
           "Option c: show the blueprint/expected pattern, not a generated future list.",
           choices=("blueprint",)),


    ]
    for group in LANDMARK_GROUPS:
        landmark = (volume.landmarks or {})[group]
        for index, name in ((0, "mev"), (1, "mav_low"), (2, "mav_high"), (3, "mrv")):
            items.append(_d(
                f"volume.landmarks.{group}.{name}", "Volume",
                f"{group} {name}", "float", float(landmark[index]), "volume.v1.yaml",
                "prescription_policy", f"Configured {name} for {group}.",
                minimum=0.0, maximum=100.0,
            ))
    # Per-region attribution scope (issue #125): the injuries YAML flag is the
    # authority and the profile may override it per region. It only controls
    # whether athlete attribution may narrow that region's local-deload scope;
    # the low back ships off because MOD-BACK-001 owns its response. Both
    # prescription paths read the resolved flag.
    for region, rule in injury_config.regions.items():
        items.append(_d(
            f"injuries.regions.{region}.attribution_scope", "Injuries",
            f"{rule.label} attribution scope", "bool",
            bool(rule.attribution_scope_enabled),
            "injuries.v1.yaml", "prescription_policy",
            "Allow athlete attribution to narrow this region's local deload "
            "to the named lift (with attributed scope, a qualifying "
            "confidence and fresh evidence). Off keeps the region-map scope.",
        ))
    return tuple(items)


SETTINGS = _definitions()
BY_KEY = {setting.key: setting for setting in SETTINGS}


def default_for(setting: SettingDefinition) -> Any:
    """The current default for one definition, including the committed YAML defaults."""
    if setting.source == PROFILE_DEFAULTS_SOURCE:
        return _read_profile_defaults()[setting.key]
    return setting.default


@dataclass(frozen=True)
class SettingsSnapshot:
    """Immutable resolved setting values with their effective source metadata."""

    values: Mapping[str, Any]

    def get(self, key: str) -> Any:
        return self.values[key]


def spinal_defaults_from_document(raw: Mapping[str, Any]) -> dict[str, Any]:
    """The spinal cap and costs from an already-parsed programme-rules document."""
    for rule in raw.get("rules") or []:
        if rule.get("id") == "PRG-SPINE-001":
            params = rule.get("params") or {}
            for key in ("cap", "costs", "set_factors", "intensity_factors"):
                if key not in params or params[key] is None:
                    raise ValueError(
                        f"programme rules missing required key: "
                        f"PRG-SPINE-001.params.{key}"
                    )
            return {
                "cap": float(params["cap"]),
                "costs": dict(params["costs"]),
                "set_factors": [dict(band) for band in params["set_factors"]],
                "intensity_factors": [
                    dict(band) for band in params["intensity_factors"]
                ],
            }
    raise ValueError("programme rules missing required rule: PRG-SPINE-001")


def _spinal_defaults() -> dict[str, Any]:
    source = paths.config_dir("rules/programme.v1.yaml")
    try:
        stamp = (str(source), source.stat().st_mtime_ns, source.stat().st_size)
    except OSError:
        stamp = (str(source), 0, 0)
    return _spinal_defaults_for_stamp(stamp)


@lru_cache(maxsize=4)
def _spinal_defaults_for_stamp(
    stamp: tuple[str, int, int],
) -> dict[str, Any]:
    del stamp
    raw = yaml_files.load_yaml_text(
        paths.config_dir("rules/programme.v1.yaml").read_text(encoding="utf-8")
    ) or {}
    return spinal_defaults_from_document(raw)


def _snapshot_values() -> dict[str, Any]:
    """Flatten every feature config file into the registry's default values.

    This is the "no overrides" snapshot. Stored profile overrides are applied later by
    ``resolved_registry``; loading all files here keeps that merge free of per-key I/O.
    """
    undulation = undulation_mod.Undulation.load()
    raw_undulation = yaml_files.load_yaml_text(
        paths.undulation_yaml().read_text(encoding="utf-8")
    ) or {}
    deload = DeloadConfig.load()
    volume = VolumeConfig.load()
    thresholds = Thresholds.load()
    decay = DecayConfig.load()
    continuity = continuity_feature.CalibrationConfig.load()
    fatigue = fatigue_feature.ModelConfig.load()
    warmup = warmup_feature.WarmupConfig.load()
    guard = RecoveryGuardConfig.load()
    values: dict[str, Any] = {
        "undulation.enabled": bool(undulation.enabled),
        "undulation.cycle_weeks": int(undulation.cycle_weeks),
        "undulation.weeks": dict(raw_undulation.get("weeks") or {}),
        "undulation.maximal_hinge_allowed": bool(
            schemes_mod.Schemes.load().maximal_hinge_allowed
        ),
        "spinal.override": _spinal_defaults(),
        "deload.enabled": bool(deload.enabled),
        "deload.scheduled.enabled": bool(deload.scheduled_enabled),
        "deload.scheduled.every_weeks": int(deload.every_weeks),
        "deload.reactive.local.enabled": bool(deload.local_enabled),
        "deload.reactive.local.scope": str(deload.local_scope),
        "deload.reactive.local.lookback_days": int(deload.local_lookback_days),
        "deload.reactive.local.scope_confidences": list(
            deload.local_scope_confidences
        ),
        "deload.reactive.enabled": bool(deload.reactive_enabled),
        "deload.reactive.consecutive_weeks": int(deload.reactive_weeks),
        "deload.reactive.consecutive_flares": int(deload.reactive_flares),
        "deload.prescription.set_reduction": int(deload.set_reduction),
        "deload.prescription.minimum_sets_per_item": int(deload.minimum_sets),
        "deload.prescription.include_essential": bool(deload.include_essential),
        "deload.prescription.load_multiplier": float(deload.load_multiplier),
        "deload.prescription.rir_add": int(deload.rir_add),
        "deload.prescription.primary_rir_cap": int(deload.primary_rir_cap),
        "volume.apply_mrv_cap": bool(volume.apply_mrv_cap),
        "volume.ledger.coverage": str(volume.ledger_coverage),
        "volume.ledger.set_accounting": str(volume.set_accounting),
        "volume.under_mev.enabled": bool(volume.under_mev_enabled),
        "volume.under_mev.weeks": int(volume.under_mev_weeks),
        "volume.under_mev.add_sets": int(volume.under_mev_add_sets),
        "volume.top_up.allow_main_top_up": bool(volume.top_up_allow_main),
        "e1rm.window_days": int(thresholds.e1rm_window_days),
        "e1rm.source": str(thresholds.e1rm_source),
        "e1rm.robust_window_days": int(thresholds.e1rm_robust_window_days),
        "e1rm.max_reliable_reps": int(thresholds.e1rm_max_reliable_reps),
        "e1rm.max_usable_reps": int(thresholds.e1rm_max_usable_reps),
        "e1rm.plausibility.enabled": bool(thresholds.plausibility_enabled),
        "e1rm.plausibility.reference_days": int(thresholds.plausibility_reference_days),
        "e1rm.plausibility.min_sets": int(thresholds.plausibility_min_sets),
        "e1rm.plausibility.max_above_reference": float(thresholds.plausibility_max_above_reference),
        "e1rm.decay.apply": bool(decay.apply),
        "e1rm.decay.grace_days": int(decay.grace_days),
        "e1rm.decay.weekly_decay": float(decay.weekly_decay),
        "e1rm.decay.max_decay": float(decay.max_decay),
        "continuity.enabled": bool(continuity.enabled),
        "continuity.apply": bool(continuity.apply),
        "continuity.min_returns_per_band": int(continuity.min_returns_per_band),
        "continuity.min_total_returns": int(continuity.min_total_returns),
        "continuity.max_gap_days": int(continuity.max_gap_days),
        "continuity.min_ratio": float(continuity.min_ratio),
        "continuity.max_ratio": float(continuity.max_ratio),
        "continuity.bootstrap_samples": int(continuity.bootstrap_samples),
        "continuity.confidence": float(continuity.confidence),
        "continuity.max_ci_width": float(continuity.max_ci_width),
        "continuity.factor_floor": float(continuity.factor_floor),
        "continuity.allow_relax_fixed": bool(continuity.allow_relax_fixed),
        "continuity.seed": int(continuity.seed),
        "fatigue.enabled": bool(fatigue.enabled),
        "fatigue.fitness_half_life_days": float(fatigue.fitness_half_life_days),
        "fatigue.fatigue_half_life_days": float(fatigue.fatigue_half_life_days),
        "fatigue.min_observations": int(fatigue.min_observations),
        "fatigue.min_span_days": int(fatigue.min_span_days),
        "fatigue.min_r2": float(fatigue.min_r2),
        "fatigue.max_condition": float(fatigue.max_condition),
        "fatigue.pooling_k": float(fatigue.pooling_k),
        "warmup.enabled": bool(warmup.enabled),
        "warmup.percents": list(warmup.percents),
        "warmup.reps": list(warmup.reps),
        "warmup.apply_to_essential": bool(warmup.apply_to_essential),
        "recovery_guard.override": {
            "lookback_days": int(guard.lookback_days),
            "active_back_symptom_days": int(guard.active_back_symptom_days),
            "windows_days": dict(guard.windows),
        },
    }
    # Injury ceiling + load adjustment (issue #96 PR A), flattened
    # from the same YAML loaders as the definition defaults.
    values.update(_injury_values(InjuryConfig.load()))
    values.update(_load_adjustment_values(thresholds.load_adjustment))
    # Profile-backed defaults live in config/settings-defaults.v1.yaml. A user override is
    # append-only and effective-dated; these values apply when the profile does not override them.
    defaults = _read_profile_defaults()
    profile_keys = {
        key for key, definition in BY_KEY.items()
        if definition.source == PROFILE_DEFAULTS_SOURCE
    }
    if set(defaults) != profile_keys:
        raise ValueError(
            "settings-defaults.v1.yaml mismatch: missing "
            f"{sorted(profile_keys - set(defaults))}, extra {sorted(set(defaults) - profile_keys)}"
        )
    values.update({key: defaults[key] for key in profile_keys})
    for group, landmark in (volume.landmarks or {}).items():
        if group not in LANDMARK_GROUPS:
            continue
        mev, mav_low, mav_high, mrv = landmark
        values[f"volume.landmarks.{group}.mev"] = float(mev)
        values[f"volume.landmarks.{group}.mav_low"] = float(mav_low)
        values[f"volume.landmarks.{group}.mav_high"] = float(mav_high)
        values[f"volume.landmarks.{group}.mrv"] = float(mrv)
    for region, rule in InjuryConfig.load().regions.items():
        values[f"injuries.regions.{region}.attribution_scope"] = bool(
            rule.attribution_scope_enabled
        )
    return values


def _config_stamp() -> tuple[tuple[str, int, int], ...]:
    return tuple(
        (str(path), path.stat().st_mtime_ns, path.stat().st_size)
        for path in sorted(paths.config_dir().rglob("*.yaml"))
    )


@lru_cache(maxsize=4)
def _snapshot_for_stamp(stamp: tuple[tuple[str, int, int], ...]) -> dict[str, Any]:
    return _snapshot_values()


def snapshot() -> SettingsSnapshot:
    # Immutable config data: cache by the exact file set/mtime/size so a profile write does
    # not parse YAML again, while a config edit cannot reuse stale definitions.
    values = _snapshot_for_stamp(_config_stamp())
    missing = sorted(set(BY_KEY) - set(values))
    extra = sorted(set(values) - set(BY_KEY))
    if missing or extra:
        raise ValueError(f"settings registry mismatch: missing {missing}, extra {extra}")
    for key, value in values.items():
        BY_KEY[key].validate(value)
    return SettingsSnapshot(values)

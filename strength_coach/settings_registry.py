"""7a settings registry: definitions plus a read-only config snapshot.

The definitions are the document `config/settings-registry.v1.yaml`.

This is the contract layer, not the profile store. Most values still come from the existing
YAML files; profile-backed settings are defined here and their defaults come from the committed
`config/settings-defaults.v1.yaml`, with user overrides held in the append-only settings profile.
Typed keys, classes, sources and ranges let the feature loaders and the profile editor share one
schema.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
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


def _load_adjustment_values(config: LoadAdjustmentConfig) -> dict[str, Any]:
    """Flatten the thresholds `load_adjustment` block to registry keys.

    Every value comes from the YAML loader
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
    while the snapshot is built (issue #96, #98 PR 2).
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


_REQUIRED_FIELDS = ("key", "group", "label", "kind", "source", "default_path", "class", "description")
_OPTIONAL_FIELDS = ("fields", "default_where", "minimum", "maximum", "choices", "choices_from")
_COERCE: Mapping[str, Callable[[Any], Any]] = {
    "bool": bool, "int": int, "float": float, "str": str, "list": list, "table": dict,
}


def _source_documents() -> dict[str, str]:
    """Registered document keys by the `config/`-relative name a definition's `source` uses."""
    root = paths.config_dir()
    return {
        path.relative_to(root).as_posix(): key
        for key in config_io.document_keys()
        if (path := config_io.document_path(key)).is_relative_to(root)
    }


def _walk(document: Any, path: list[Any]) -> Any:
    """Follow one `default_path`; a mapping step selects the list item with those fields."""
    node = document
    for step in path:
        if isinstance(step, Mapping):
            node = next(
                item for item in node
                if all(item.get(name) == value for name, value in step.items())
            )
        else:
            node = node[step]
    return node


def _template_entries(template: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Expand one template over the groups or regions that configuration declares."""
    over = template["over"]
    entry = template["entry"]
    if over == "landmark_groups":
        scopes = [
            ({"group": group, "name": variant["name"]}, list(variant["path"]))
            for group in LANDMARK_GROUPS
            for variant in template["variants"]
        ]
    elif over == "injury_regions":
        scopes = [
            ({"region": region, "region_label": rule.label}, [])
            for region, rule in InjuryConfig.load().regions.items()
        ]
    else:
        raise ValueError(f"settings registry: unknown template list {over!r}")
    entries = []
    for names, tail in scopes:
        expanded = dict(entry)
        for field in ("key", "label", "description"):
            expanded[field] = entry[field].format(**names)
        expanded["default_path"] = [
            step.format(**names) if isinstance(step, str) else step
            for step in entry["default_path"]
        ] + tail
        entries.append(expanded)
    return entries


def _definition(
    entry: Mapping[str, Any],
    documents: Mapping[str, str],
    loaded: dict[str, Any],
) -> SettingDefinition:
    """Build one definition, reading its default from the document that owns it."""
    key = str(entry.get("key"))
    missing = [name for name in _REQUIRED_FIELDS if entry.get(name) is None]
    unknown = sorted(set(entry) - set(_REQUIRED_FIELDS) - set(_OPTIONAL_FIELDS))
    if missing or unknown:
        raise ValueError(f"settings registry {key}: missing {missing}, unknown {unknown}")
    kind, classification, source = entry["kind"], entry["class"], entry["source"]
    if kind not in _COERCE or classification not in CLASSES or source not in documents:
        raise ValueError(
            f"settings registry {key}: bad kind, class or source "
            f"({kind!r}, {classification!r}, {source!r})"
        )
    if source not in loaded:
        loaded[source] = config_io.load_yaml(documents[source])[0]
    try:
        value = _walk(loaded[source], entry["default_path"])
        if "default_where" in entry:
            section, flag = entry["default_where"]
            [value] = [name for name, item in value.items() if item[section].get(flag)]
        if "fields" in entry:
            value = {name: value[name] for name in entry["fields"]}
    except (KeyError, IndexError, TypeError, StopIteration, ValueError) as exc:
        raise ValueError(
            f"{source} missing required key for setting {key}: {entry['default_path']}"
        ) from exc
    if value is None:
        raise ValueError(f"{source} missing required key for setting {key}: {entry['default_path']}")
    choices = tuple(entry.get("choices") or ())
    if entry.get("choices_from") == "injury_regions":
        choices = tuple(InjuryConfig.load().regions)
    return SettingDefinition(
        key=key,
        group=entry["group"],
        label=entry["label"],
        kind=kind,
        default=_COERCE[kind](value),
        source=source,
        classification=classification,
        description=entry["description"],
        minimum=entry.get("minimum"),
        maximum=entry.get("maximum"),
        choices=choices,
    )


def _load_definitions() -> tuple[SettingDefinition, ...]:
    """Every editable setting, from `config/settings-registry.v1.yaml`, in UI order."""
    raw, _source = config_io.load_yaml("settings_registry")
    if not isinstance(raw, Mapping) or str(raw.get("schema_version")) != "1.0.0":
        raise ValueError("settings-registry.v1.yaml must declare schema_version 1.0.0")
    entries = list(raw["settings"])
    for template in raw["templates"]:
        entries.extend(_template_entries(template))
    documents = _source_documents()
    loaded: dict[str, Any] = {PROFILE_DEFAULTS_SOURCE: {"defaults": _PROFILE_DEFAULTS}}
    definitions = tuple(_definition(entry, documents, loaded) for entry in entries)
    if len({definition.key for definition in definitions}) != len(definitions):
        raise ValueError("settings-registry.v1.yaml repeats a setting key")
    return definitions


SETTINGS = _load_definitions()
BY_KEY = {setting.key: setting for setting in SETTINGS}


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


def default_for(setting: SettingDefinition, current: SettingsSnapshot | None = None) -> Any:
    """The value in use for one setting without a profile override.

    Read from the snapshot that `resolved_registry` starts from, so the two cannot differ.
    A caller that reports many settings passes one snapshot as `current`.
    """
    return (current or snapshot()).values[setting.key]

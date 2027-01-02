"""Settings profile: append-only overrides and prescription snapshots."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from types import MappingProxyType
from typing import Any, cast

from strength_coach import settings_registry
from strength_coach.domain.load_adjustment import LoadAdjustmentConfig
from strength_coach.features import continuity_calibration as continuity_feature
from strength_coach.features import deload as deload_feature
from strength_coach.features import e1rm_decay as decay_feature
from strength_coach.features import fatigue_fitness as fatigue_feature
from strength_coach.features import injury_signal as injury_signal_feature
from strength_coach.features import recovery_guard as guard_feature
from strength_coach.features import vbt_settings as vbt_settings_feature
from strength_coach.features import volume as volume_feature
from strength_coach.prescribe import minimum_session as minimum_session_feature
from strength_coach.prescribe import undulation as undulation_feature
from strength_coach.prescribe import warmup as warmup_feature
from strength_coach.prescribe.config import Thresholds
from strength_coach.prescribe.inputs import ConfigBundle
from strength_coach.store import repositories

TOP_SET_MODE_KEY = "resolver.top_set.mode"
# Legacy persisted values are normalised on load, never rewritten (append-only profiles).
# ask/on were the R8 offer/confirm pair; off/required preserve their effective behaviour.
TOP_SET_MODE_LEGACY = {"ask": "off", "on": "required"}


def _normalise_top_set_mode(overrides: Mapping[str, Any]) -> dict[str, Any]:
    normalised = dict(overrides)
    value = normalised.get(TOP_SET_MODE_KEY)
    if isinstance(value, str) and value in TOP_SET_MODE_LEGACY:
        normalised[TOP_SET_MODE_KEY] = TOP_SET_MODE_LEGACY[value]
    return normalised


def _normalise_guard_override(value: Any) -> Any:
    """Convert a legacy hours-based guard override to calendar days.

    Stored profiles are append-only, so an older row can still carry ``windows_hours``. The
    conversion uses the same ceiling the old hour arithmetic applied (12 h -> 1 day), which
    keeps the resolved guard dates unchanged. No stored row is rewritten.
    """
    if not isinstance(value, dict) or "windows_hours" not in value:
        return value
    if "windows_days" in value:
        raise ValueError(
            "recovery_guard.override must use windows_days or legacy windows_hours, not both"
        )
    hours = value.get("windows_hours")
    if not isinstance(hours, dict) or not all(
        isinstance(key, str)
        and isinstance(item, int)
        and not isinstance(item, bool)
        and item >= 1
        for key, item in hours.items()
    ):
        raise ValueError("recovery-guard windows_hours must be a map of positive integers")
    normalised = {
        str(key): item for key, item in value.items() if key != "windows_hours"
    }
    normalised["windows_days"] = {
        str(key): max(1, math.ceil(item / 24)) for key, item in hours.items()
    }
    return normalised


def _normalise_overrides(overrides: Mapping[str, Any]) -> dict[str, Any]:
    """Apply the compatibility rewrites every read of stored overrides needs."""
    normalised = _normalise_top_set_mode(overrides)
    # Retired in issue #125: the scheduled deload always anchors on the
    # declared block start, so a stored anchor_required override no longer
    # names a setting. Drop it on read; the append-only row is not rewritten.
    normalised.pop("deload.scheduled.anchor_required", None)
    if "recovery_guard.override" in normalised:
        normalised["recovery_guard.override"] = _normalise_guard_override(
            normalised["recovery_guard.override"]
        )
    return normalised


def _strict_guard_int(value: Any, name: str, *, minimum: int) -> int:
    """Reject coerced types (strings, floats, bools) in a recovery-guard override."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"recovery-guard {name} must be an integer")
    if value < minimum:
        raise ValueError(f"recovery-guard {name} must be at least {minimum}")
    return value


def _loads(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    data = json.loads(value)
    if not isinstance(data, dict):
        raise ValueError("settings_profile overrides must be an object")
    return data


def latest(conn, on_date: str) -> dict[str, Any] | None:
    row = repositories.settings_profile_latest(conn, on_date)
    if row is None:
        return None
    return {
        "profile_id": int(cast(Any, row["profile_id"])),
        "effective_from": str(row["effective_from"]),
        "overrides": _normalise_overrides(_loads(cast(Any, row["overrides_json"]))),
        "created_at": str(row["created_at"]),
        "reason": row.get("reason"),
    }


def history(conn) -> list[dict[str, Any]]:
    return [
        {
            "profile_id": int(cast(Any, row["profile_id"])),
            "effective_from": str(row["effective_from"]),
            "overrides": _loads(cast(Any, row["overrides_json"])),
            "created_at": str(row["created_at"]),
            "reason": row.get("reason"),
        }
        for row in repositories.settings_profile_history(conn)
    ]


_BUDGET_TOTAL_KEYS = ("weekly_total", "weekly_total_effective")


def _without_budget_totals(value: Mapping[str, Any]) -> dict[str, Any]:
    """Budget totals are derived from the target rows, never stored as overrides."""
    clean = dict(value)
    for key in _BUDGET_TOTAL_KEYS:
        clean.pop(key, None)
    return clean


def _validate_overrides(
    overrides: Mapping[str, Any], *, allow_guarded: bool = False,
) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for key, value in overrides.items():
        if key == "budget":
            if not isinstance(value, dict):
                raise ValueError("budget override must be an object")
            clean["budget"] = _without_budget_totals(value)
            continue
        definition = settings_registry.BY_KEY.get(str(key))
        if definition is None:
            raise ValueError(f"unknown settings key {key!r}")
        if definition.classification == "guarded_safety" and not allow_guarded:
            raise ValueError(f"{key} is guarded safety and needs confirmation")
        definition.validate(value)
        if key == "spinal.override":
            if not isinstance(value, dict):
                raise ValueError("spinal.override must be an object")
            cap = value.get("cap")
            costs = value.get("costs") or {}
            if cap is not None and float(cap) <= 0:
                raise ValueError("spinal cap must be positive")
            if not isinstance(costs, dict) or not all(
                isinstance(k, str) and isinstance(v, (int, float))
                for k, v in costs.items()
            ):
                raise ValueError("spinal costs must be a map of numbers")
        if key == "recovery_guard.override":
            value = _normalise_guard_override(value)
            if not isinstance(value, dict):
                raise ValueError("recovery_guard.override must be an object")
            unknown = sorted(
                set(value) - {"lookback_days", "active_back_symptom_days", "windows_days"}
            )
            if unknown:
                raise ValueError(
                    "recovery_guard.override has unsupported keys: " + ", ".join(unknown)
                )
            if "lookback_days" in value:
                _strict_guard_int(value["lookback_days"], "lookback", minimum=1)
            if "active_back_symptom_days" in value:
                _strict_guard_int(
                    value["active_back_symptom_days"], "symptom window", minimum=0
                )
            windows = value.get("windows_days") or {}
            if not isinstance(windows, dict) or not all(
                isinstance(k, str)
                and isinstance(v, int)
                and not isinstance(v, bool)
                and v >= 1
                for k, v in windows.items()
            ):
                raise ValueError(
                    "recovery-guard windows must be a map of positive integer days"
                )
            unknown_windows = sorted(set(windows) - set(guard_feature.WINDOW_KEYS))
            if unknown_windows:
                raise ValueError(
                    "recovery_guard.override windows_days has unsupported keys: "
                    + ", ".join(unknown_windows)
                )
        clean[str(key)] = value
    if "budget" in clean:
        from strength_coach.prescribe.volume_budget import BudgetConfig
        BudgetConfig.load(profile_budget=clean["budget"])
    if any(str(key).startswith("vbt.") for key in clean):
        _vbt_settings(resolved_registry(clean))
    if any(
        str(key).startswith(("load_adjustment.", "injuries.load_ceiling."))
        for key in clean
    ):
        # Kind/range checks cannot see inside the factor-band list or
        # the corroborating subset; constructing the effective config
        # from the merged registry fails fast at save time instead of
        # at the next prescribe (issue #96).
        _load_adjustment_from_values(resolved_registry(clean))
    if any(str(key).startswith("injuries.") for key in clean):
        _validate_injury_values(resolved_registry(clean))
    if "deload.reactive.local.scope_confidences" in clean:
        # The list kind cannot see inside the entries; hold a save to the
        # YAML vocabulary rules (issue #125).
        deload_feature.validate_scope_confidences(
            clean["deload.reactive.local.scope_confidences"]
        )
    return clean


def _validate_injury_values(
    values: Mapping[str, Any], regions: Mapping[str, Any] | None = None,
) -> None:
    """Cross-field injury policy checks the per-key kinds cannot see.

    The mild/full boundary must split the 0-3 scale with no gap, and the
    back-flare region must exist (the registry choices already pin the
    last). Fails at save time, not at the next prescribe (issue #98 PR 2).
    """
    if regions is None:
        regions = injury_signal_feature.InjuryConfig.load().regions
    mild_max = int(values["injuries.flare_severity.mild_max_level"])
    full_min = int(values["injuries.flare_severity.full_min_level"])
    if mild_max < 1 or full_min != mild_max + 1 or full_min > 3:
        raise ValueError(
            "injuries.flare_severity must split the symptom scale with "
            f"no gap, got mild_max_level={mild_max} full_min_level={full_min}"
        )
    back_region = str(values["injuries.policy.back_flare_region"])
    if back_region not in regions:
        raise ValueError(
            f"injuries.policy.back_flare_region names unconfigured region {back_region!r}"
        )
    for key in values:
        prefix = "injuries.regions."
        suffix = ".attribution_scope"
        if str(key).startswith(prefix) and str(key).endswith(suffix):
            region = str(key)[len(prefix):-len(suffix)]
            if region not in regions:
                raise ValueError(
                    f"{key} names unconfigured region {region!r}"
                )


def _load_adjustment_from_values(
    values: Mapping[str, Any],
) -> LoadAdjustmentConfig:
    """The effective load-adjustment config from resolved registry values.

    Rebuilds the thresholds document shape and lets
    `LoadAdjustmentConfig.from_document` validate it, so a profile
    override is held to exactly the YAML rules (descending
    downward-only bands, corroborating subset, working-RIR cap).
    Values may be frozen tuples/mappingproxies from an input
    document; the constructor accepts both.
    """
    return LoadAdjustmentConfig.from_document({
        "load_adjustment": {
            "factor_bands": values["load_adjustment.factor_bands"],
            "rir_cap": values["load_adjustment.rir_cap"],
            "lift": {
                "weights": {
                    "e1rm": values["load_adjustment.lift.weights.e1rm"],
                    "rir": values["load_adjustment.lift.weights.rir"],
                    "vbt": values["load_adjustment.lift.weights.vbt"],
                },
                "rir_reference": values["load_adjustment.lift.rir_reference"],
                "e1rm_tolerance": values["load_adjustment.lift.e1rm_tolerance"],
                "velocity_tolerance": values[
                    "load_adjustment.lift.velocity_tolerance"
                ],
                "prior_window_days": values[
                    "load_adjustment.lift.prior_window_days"
                ],
                "trigger_threshold": values[
                    "load_adjustment.lift.trigger_threshold"
                ],
                "corroborating": values["load_adjustment.lift.corroborating"],
            },
        },
    })


def resolved_registry(overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    values = dict(settings_registry.snapshot().values)
    for key, value in _normalise_overrides(overrides or {}).items():
        if key == "budget":
            continue
        definition = settings_registry.BY_KEY.get(str(key))
        if definition is None:
            raise ValueError(f"unknown settings key {key!r}")
        definition.validate(value)
        values[str(key)] = value
    return values


def budget_overrides(conn, on_date: str) -> dict[str, Any]:
    row = latest(conn, on_date)
    if row is None:
        return {}
    budget = row["overrides"].get("budget")
    return _without_budget_totals(budget) if isinstance(budget, dict) else {}


_TOP_UP_KEYS = ("allow_main_top_up",)


def top_up_overrides(conn, on_date: str) -> dict[str, Any]:
    """Flat shared top-up overrides for the current profile, if any."""
    row = latest(conn, on_date)
    if row is None:
        return {}
    overrides = row["overrides"]
    return {
        key: overrides[f"volume.top_up.{key}"]
        for key in _TOP_UP_KEYS
        if f"volume.top_up.{key}" in overrides
    }


def top_up_values(values: Mapping[str, Any]) -> dict[str, Any]:
    """Shared top-up policy from a resolved settings registry mapping."""
    return {
        key: values[f"volume.top_up.{key}"] for key in _TOP_UP_KEYS
    }


def save(
    conn,
    *,
    set_values: Mapping[str, Any] | None = None,
    unset: list[str] | None = None,
    reset: bool = False,
    effective_from: str | None = None,
    guard_confirmed: bool = False,
    reason: str | None = None,
    resolver_enable_confirmed: bool = False,
) -> dict[str, Any]:
    day = str(effective_from or dt.date.today().isoformat())
    requested = {str(key): value for key, value in (set_values or {}).items()}
    current = latest(conn, day)
    vbt_change = (
        any(str(key).startswith("vbt.") for key in requested)
        or any(str(key).startswith("vbt.") for key in (unset or []))
        or (
            reset
            and current is not None
            and any(str(key).startswith("vbt.") for key in current["overrides"])
        )
    )
    if vbt_change and not (reason or "").strip():
        raise ValueError("VBT policy changes require a reason")
    inherited = {} if reset or current is None else dict(current["overrides"])
    merged = dict(inherited)
    for key in unset or []:
        merged.pop(str(key), None)
    for key, value in requested.items():
        merged[key] = value
    before = resolved_registry(inherited)
    after = resolved_registry(merged)
    if (
        not bool(before.get("resolver.enabled"))
        and bool(after.get("resolver.enabled"))
        and not resolver_enable_confirmed
    ):
        raise ValueError(
            "resolver.enabled requires explicit confirmation; pass "
            "resolver_enable_confirmed / --resolver-enable-confirm"
        )
    guarded = [
        key for key in merged
        if key == "spinal.override"
        or settings_registry.BY_KEY.get(str(key), None) is not None
        and settings_registry.BY_KEY[str(key)].classification == "guarded_safety"
    ]
    if guarded and not guard_confirmed:
        raise ValueError("guarded settings require confirmation: " + ", ".join(sorted(guarded)))
    if guarded and not (reason or "").strip():
        raise ValueError("guarded settings require a reason")
    merged = _validate_overrides(merged, allow_guarded=guard_confirmed)
    repositories.append_settings_profile(
        conn, effective_from=day, overrides=merged, reason=(reason or None),
    )
    # A save effective for a live plan's date supersedes that plan when the effective
    # plan-affecting inputs changed (strength-app#5). Comparison is per plan for_date,
    # so a future-effective save leaves today's plan alone, and a no-op save changes no
    # fingerprint. Nothing is regenerated; the athlete requests a new plan explicitly.
    # Imported lazily: plan_validity reads settings through this module.
    from strength_coach import plan_validity

    plan_validity.invalidate_live_plans(conn)
    # A lowered dwell target must not strand every over-cap lift outside automatic selection;
    # the pass is part of the same effective-dated save. See docs/technical/methodology/DWELL-AND-ROTATION.md.
    before_target = int(before.get("resolver.dwell.target", 0) or 0)
    after_target = int(after.get("resolver.dwell.target", 0) or 0)
    if after_target > 0 and after_target != before_target:
        from strength_coach.features import dwell as dwell_feature

        dwell_feature.reconcile(conn, after_target)
    return state(conn, day)


def budget_snapshot(config) -> dict[str, Any]:
    data = asdict(config)
    data.pop("source_path", None)
    # Derived from the pattern registry document, not a budget setting:
    # the patterns document is the authority and is snapshotted with the
    # gathered inputs, so it does not belong in the budget snapshot.
    data.pop("pattern_volume_keys", None)
    return data


def state(conn, on_date: str) -> dict[str, Any]:
    from strength_coach.prescribe.volume_budget import BudgetConfig

    row = latest(conn, on_date)
    overrides = row["overrides"] if row else {}
    resolved = resolved_registry(overrides)
    budget_config = BudgetConfig.load(conn=conn, on_date=on_date)
    budget = budget_snapshot(budget_config)
    # The band bounds the column the engine plans against; a policy override can change it.
    budget["high_band"] = budget_config.high_band(
        str(resolved.get("volume.ledger.set_accounting") or budget_config.set_accounting)
    )
    return {
        "profile_id": row["profile_id"] if row else None,
        "effective_from": row["effective_from"] if row else None,
        "reason": row["reason"] if row else None,
        "overrides": overrides,
        "resolved": resolved,
        "budget": budget,
        "history": history(conn),
    }


def snapshot_prescription(conn, prescription_id: str, on_date: str) -> None:
    from strength_coach.prescribe.volume_budget import BudgetConfig

    if repositories.prescription_profile(conn, prescription_id) is not None:
        return
    row = latest(conn, on_date)
    overrides = row["overrides"] if row else {}
    settings = {
        "registry": resolved_registry(overrides),
        "budget": budget_snapshot(BudgetConfig.load(conn=conn, on_date=on_date)),
    }
    encoded = json.dumps(settings, sort_keys=True, default=str)
    repositories.append_prescription_profile(
        conn,
        prescription_id=prescription_id,
        profile_id=row["profile_id"] if row else None,
        settings=settings,
        config_hash=hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
    )


def _vbt_settings(values: Mapping[str, Any]) -> vbt_settings_feature.VbtSettings:
    return vbt_settings_feature.VbtSettings(
        window_days=int(values["vbt.window_days"]),
        min_sets_lift=int(values["vbt.min_sets_lift"]),
        min_sessions_lift=int(values["vbt.min_sessions_lift"]),
        min_sets_family=int(values["vbt.min_sets_family"]),
        min_distinct_loads=int(values["vbt.min_distinct_loads"]),
        min_load_span=float(values["vbt.min_load_span"]),
        min_load_fraction=float(values["vbt.min_load_fraction"]),
        load_extrapolation_fraction=float(values["vbt.load_extrapolation_fraction"]),
        load_median_fallback_fraction=float(values["vbt.load_median_fallback_fraction"]),
        max_extrapolated_band_mps=float(values["vbt.max_extrapolated_band_mps"]),
        interpolated_rir_high=int(values["vbt.interpolated_rir_high"]),
        reps_min=int(values["vbt.reps_min"]),
        reps_max=int(values["vbt.reps_max"]),
        fit_rir_low=int(values["vbt.fit_rir_low"]),
        fit_rir_high=int(values["vbt.fit_rir_high"]),
        outlier_k=float(values["vbt.outlier_k"]),
        outlier_min_group=int(values["vbt.outlier_min_group"]),
        outlier_passes=int(values["vbt.outlier_passes"]),
        pooled_min_sets_per_rep=int(values["vbt.pooled_min_sets_per_rep"]),
        min_distinct_reps=int(values["vbt.min_distinct_reps"]),
        target_rir_low=int(values["vbt.target_rir_low"]),
        target_rir_high=int(values["vbt.target_rir_high"]),
        unreliable_exercises=tuple(str(v) for v in values["vbt.unreliable_exercises"]),
    )


@dataclass(frozen=True)
class FeatureSettings:
    """Feature switches resolved for a single athlete settings profile."""

    profile_id: int | None
    undulation: undulation_feature.Undulation
    maximal_hinge_allowed: bool
    spinal_cap: float
    spinal_costs: dict[str, float]
    spinal_set_factors: list[dict[str, float]]
    spinal_intensity_factors: list[dict[str, float]]
    deload: deload_feature.DeloadConfig
    volume: volume_feature.VolumeConfig
    thresholds: Thresholds
    # Injury load ceiling (injuries.v1.yaml `load_ceiling`, profile-
    # overridable). Carried as scalars, not a whole InjuryConfig:
    # the region/link table stays with the config bundle each
    # prescription path already builds, and only the ceiling values
    # are profile policy.
    injury_ceiling_direct: float
    injury_ceiling_indirect: float
    # Structural injury policy (issue #98 PR 2). The flare boundary and
    # back-flare region overrides are Rust-core-only (flag-off keeps the
    # YAML boundary and low_back semantics); the generic ceiling derives
    # its skipped region from that back-flare region. YAML defaults via
    # the registry snapshot.
    injury_flare_mild_max_level: int
    injury_flare_full_min_level: int
    injury_back_flare_region: str
    # Per-region attribution scope (issue #125), resolved from the injuries
    # YAML flag plus any profile override. Unlike the structural policy
    # above it applies on BOTH paths: flag-off Python and the Rust core read
    # the same flag, so a change cannot split the two derivations.
    injury_attribution_scope: Mapping[str, bool]
    vbt: vbt_settings_feature.VbtSettings
    decay: decay_feature.DecayConfig
    continuity: continuity_feature.CalibrationConfig
    fatigue: fatigue_feature.ModelConfig
    warmup: warmup_feature.WarmupConfig
    guard: guard_feature.RecoveryGuardConfig
    minimum_session: minimum_session_feature.MinimumSessionConfig
    budget: Any

    def injury_config(
        self,
        base: injury_signal_feature.InjuryConfig,
        *,
        include_structural_overrides: bool = False,
    ) -> injury_signal_feature.InjuryConfig:
        """`base` (YAML region/link table) with profile injury policy applied.

        Ceiling values are profile-overridable on both prescription
        paths. The structural policy (`flare_severity` boundary and
        `policy.back_flare_region`) is Rust-core-only
        (`include_structural_overrides`): flag-off Python keeps the YAML
        boundary and its low_back back-flare semantics, an explicitly
        documented divergence (issue #98 PR 2). The generic ceiling skips
        the effective back-flare region, so no separate exclusion list
        exists. YAML remains the default for every value when no override
        is stored because the registry snapshot carries it.
        """
        _validate_injury_values({
            "injuries.flare_severity.mild_max_level": (
                self.injury_flare_mild_max_level
            ),
            "injuries.flare_severity.full_min_level": (
                self.injury_flare_full_min_level
            ),
            "injuries.policy.back_flare_region": self.injury_back_flare_region,
        }, base.regions)
        if include_structural_overrides:
            regions = {
                name: replace(
                    rule,
                    back_flare_enabled=name == self.injury_back_flare_region,
                    attribution_scope_enabled=bool(
                        self.injury_attribution_scope.get(
                            name, rule.attribution_scope_enabled
                        )
                    ),
                )
                for name, rule in base.regions.items()
            }
            flare_mild = int(self.injury_flare_mild_max_level)
            flare_full = int(self.injury_flare_full_min_level)
        else:
            regions = {
                name: replace(
                    rule,
                    attribution_scope_enabled=bool(
                        self.injury_attribution_scope.get(
                            name, rule.attribution_scope_enabled
                        )
                    ),
                )
                for name, rule in base.regions.items()
            }
            flare_mild = base.flare_mild_max_level
            flare_full = base.flare_full_min_level
        return replace(
            base,
            regions=MappingProxyType(regions),
            ceiling_direct=float(self.injury_ceiling_direct),
            ceiling_indirect=float(self.injury_ceiling_indirect),
            flare_mild_max_level=flare_mild,
            flare_full_min_level=flare_full,
        )


def features_from_documents(
    values: Mapping[str, Any],
    overrides: Mapping[str, Any],
    config: ConfigBundle,
    *,
    profile_id: int | None = None,
    budget: Any = None,
) -> FeatureSettings:
    """Resolve every feature setting from already-gathered inputs.

    Pure: `values` is the flattened settings registry, `overrides` the stored profile overrides
    and `config` every YAML document the feature layer reads. The registry defines which keys
    exist; this function only merges the overrides on top of the document defaults and returns
    immutable config objects. It computes no training decision and writes nothing.
    """
    from strength_coach.prescribe.volume_budget import BudgetConfig

    overrides = _normalise_overrides(overrides)
    # Each block below applies only its own overrides, so a missing key keeps the YAML default.
    undulation = undulation_feature.Undulation.from_document(config.undulation)
    if "undulation.enabled" in overrides or "undulation.cycle_weeks" in overrides:
        weeks = undulation.weeks
        if "undulation.weeks" in overrides:
            weeks = {int(key): value for key, value in overrides["undulation.weeks"].items()}
        undulation = replace(
            undulation,
            enabled=bool(values["undulation.enabled"]),
            cycle_weeks=int(values["undulation.cycle_weeks"]),
            weeks=weeks,
        )

    # --- scheduled and reactive deload ---
    deload = deload_feature.DeloadConfig.from_document(config.deload)
    deload = replace(
        deload,
        enabled=bool(values["deload.enabled"]),
        scheduled_enabled=bool(values["deload.scheduled.enabled"]),
        every_weeks=int(values["deload.scheduled.every_weeks"]),
        reactive_enabled=bool(values["deload.reactive.enabled"]),
        reactive_weeks=int(values["deload.reactive.consecutive_weeks"]),
        reactive_flares=int(values["deload.reactive.consecutive_flares"]),
        local_enabled=bool(values["deload.reactive.local.enabled"]),
        local_scope=str(values["deload.reactive.local.scope"]),
        local_lookback_days=int(values["deload.reactive.local.lookback_days"]),
        local_scope_confidences=deload_feature.validate_scope_confidences(
            values["deload.reactive.local.scope_confidences"]
        ),
        set_reduction=int(values["deload.prescription.set_reduction"]),
        minimum_sets=int(values["deload.prescription.minimum_sets_per_item"]),
        include_essential=bool(values["deload.prescription.include_essential"]),
        load_multiplier=float(values["deload.prescription.load_multiplier"]),
        rir_add=int(values["deload.prescription.rir_add"]),
        primary_rir_cap=int(values["deload.prescription.primary_rir_cap"]),
    )

    # --- weekly volume ledger, landmarks and under-MEV progression ---
    volume = volume_feature.VolumeConfig.from_document(
        config.volume, config.volume_indirect, patterns_document=config.patterns
    )
    landmarks = dict(volume.landmarks or {})
    for group in settings_registry.LANDMARK_GROUPS:
        if group not in landmarks and not any(
            f"volume.landmarks.{group}.{name}" in overrides
            for name in ("mev", "mav_low", "mav_high", "mrv")
        ):
            continue
        landmark = list(landmarks.get(group) or (0.0, 0.0, 0.0, 0.0))
        for index, name in enumerate(("mev", "mav_low", "mav_high", "mrv")):
            key = f"volume.landmarks.{group}.{name}"
            if key in overrides:
                landmark[index] = float(overrides[key])
        landmarks[group] = (landmark[0], landmark[1], landmark[2], landmark[3])
    volume = replace(
        volume,
        landmarks=landmarks,
        apply_mrv_cap=bool(values["volume.apply_mrv_cap"]),
        ledger_coverage=str(values["volume.ledger.coverage"]),
        set_accounting=str(values["volume.ledger.set_accounting"]),
        under_mev_enabled=bool(values["volume.under_mev.enabled"]),
        under_mev_weeks=int(values["volume.under_mev.weeks"]),
        under_mev_add_sets=int(values["volume.under_mev.add_sets"]),
        top_up_allow_main=bool(values["volume.top_up.allow_main_top_up"]),
    )

    # --- e1RM estimation and plausibility ---
    # Thresholds.from_document still parses (and fail-fast validates)
    # the YAML load_adjustment block; the resolved registry values
    # then replace it, so a profile override is the effective config
    # on the flag-off path and, via the exporter's
    # view.features.thresholds, in the flag-on document.
    thresholds = Thresholds.from_document(config.thresholds)
    thresholds = replace(
        thresholds,
        e1rm_window_days=int(values["e1rm.window_days"]),
        e1rm_source=str(values["e1rm.source"]),
        e1rm_robust_window_days=int(values["e1rm.robust_window_days"]),
        e1rm_max_reliable_reps=int(values["e1rm.max_reliable_reps"]),
        e1rm_max_usable_reps=int(values["e1rm.max_usable_reps"]),
        plausibility_enabled=bool(values["e1rm.plausibility.enabled"]),
        plausibility_reference_days=int(values["e1rm.plausibility.reference_days"]),
        plausibility_min_sets=int(values["e1rm.plausibility.min_sets"]),
        plausibility_max_above_reference=float(
            values["e1rm.plausibility.max_above_reference"]
        ),
        load_adjustment=_load_adjustment_from_values(values),
    )
    if thresholds.e1rm_max_reliable_reps > thresholds.e1rm_max_usable_reps:
        raise ValueError(
            "e1rm.max_reliable_reps must not exceed e1rm.max_usable_reps"
        )

    # --- velocity-based training and load decay ---
    vbt = _vbt_settings(values)

    decay = decay_feature.DecayConfig.from_document(config.decay)
    decay = replace(
        decay,
        apply=bool(values["e1rm.decay.apply"]),
        grace_days=float(values["e1rm.decay.grace_days"]),
        weekly_decay=float(values["e1rm.decay.weekly_decay"]),
        max_decay=float(values["e1rm.decay.max_decay"]),
    )


    continuity = continuity_feature.CalibrationConfig.from_document(config.continuity)
    continuity = replace(
        continuity,
        enabled=bool(values["continuity.enabled"]),
        apply=bool(values["continuity.apply"]),
        min_returns_per_band=int(values["continuity.min_returns_per_band"]),
        min_total_returns=int(values["continuity.min_total_returns"]),
        max_gap_days=int(values["continuity.max_gap_days"]),
        min_ratio=float(values["continuity.min_ratio"]),
        max_ratio=float(values["continuity.max_ratio"]),
        bootstrap_samples=int(values["continuity.bootstrap_samples"]),
        confidence=float(values["continuity.confidence"]),
        max_ci_width=float(values["continuity.max_ci_width"]),
        factor_floor=float(values["continuity.factor_floor"]),
        allow_relax_fixed=bool(values["continuity.allow_relax_fixed"]),
        seed=int(values["continuity.seed"]),
    )

    fatigue = fatigue_feature.ModelConfig.from_document(config.fatigue)
    fatigue = replace(
        fatigue,
        enabled=bool(values["fatigue.enabled"]),
        fitness_half_life_days=float(values["fatigue.fitness_half_life_days"]),
        fatigue_half_life_days=float(values["fatigue.fatigue_half_life_days"]),
        min_observations=int(values["fatigue.min_observations"]),
        min_span_days=int(values["fatigue.min_span_days"]),
        min_r2=float(values["fatigue.min_r2"]),
        max_condition=float(values["fatigue.max_condition"]),
        pooling_k=float(values["fatigue.pooling_k"]),
    )


    warmup = warmup_feature.WarmupConfig.from_document(config.warmup)
    warmup = replace(
        warmup,
        enabled=bool(values["warmup.enabled"]),
        percents=tuple(float(x) for x in (values["warmup.percents"] or [])),
        reps=tuple(int(x) for x in (values["warmup.reps"] or [])),
        apply_to_essential=bool(values["warmup.apply_to_essential"]),
    )

    guard = guard_feature.RecoveryGuardConfig.from_document(config.guard)
    guard_override = overrides.get("recovery_guard.override") or {}
    if guard_override:
        windows = {str(k): int(v) for k, v in guard.windows.items()}
        windows.update({
            str(k): int(v)
            for k, v in (guard_override.get("windows_days") or {}).items()
        })
        guard = replace(
            guard,
            lookback_days=int(guard_override.get("lookback_days", guard.lookback_days)),
            active_back_symptom_days=int(
                guard_override.get("active_back_symptom_days",
                                   guard.active_back_symptom_days)
            ),
            windows=windows,
        )

    minimum_session = (
        minimum_session_feature.MinimumSessionConfig.from_document(
            config.minimum_session
        )
    )

    spinal_base = settings_registry.spinal_defaults_from_document(config.programme_rules)
    spinal_override = overrides.get("spinal.override") or {}
    spinal_cap = float(spinal_override.get("cap", spinal_base["cap"]))
    spinal_costs = {
        **{str(k): float(v) for k, v in (spinal_base.get("costs") or {}).items()},
        **{str(k): float(v) for k, v in (spinal_override.get("costs") or {}).items()},
    }
    def _bands(key: str) -> list[dict[str, float]]:
        raw = spinal_override.get(key, spinal_base.get(key))
        if not raw:
            raise ValueError(
                f"programme rules missing required key: PRG-SPINE-001.params.{key}"
            )
        return [
            {"max": float(band["max"]), "factor": float(band["factor"])}
            for band in raw
        ]
    spinal_set_factors = _bands("set_factors")
    spinal_intensity_factors = _bands("intensity_factors")
    if budget is None:
        budget = BudgetConfig.from_document(
            config.volume, config.volume_indirect,
            profile_top_up=top_up_values(values),
            patterns_document=config.patterns,
        )
    return FeatureSettings(
        profile_id=profile_id,
        undulation=undulation,
        maximal_hinge_allowed=bool(values["undulation.maximal_hinge_allowed"]),
        spinal_cap=spinal_cap,
        spinal_costs=spinal_costs,
        spinal_set_factors=spinal_set_factors,
        spinal_intensity_factors=spinal_intensity_factors,
        deload=deload,
        volume=volume,
        thresholds=thresholds,
        injury_ceiling_direct=float(values["injuries.load_ceiling.direct"]),
        injury_ceiling_indirect=float(values["injuries.load_ceiling.indirect"]),
        injury_flare_mild_max_level=int(
            values["injuries.flare_severity.mild_max_level"]
        ),
        injury_flare_full_min_level=int(
            values["injuries.flare_severity.full_min_level"]
        ),
        injury_back_flare_region=str(
            values["injuries.policy.back_flare_region"]
        ),
        injury_attribution_scope=MappingProxyType({
            key[len("injuries.regions."):-len(".attribution_scope")]: bool(value)
            for key, value in values.items()
            if key.startswith("injuries.regions.")
            and key.endswith(".attribution_scope")
        }),
        vbt=vbt,
        decay=decay,
        continuity=continuity,
        fatigue=fatigue,
        warmup=warmup,
        guard=guard,
        minimum_session=minimum_session,
        budget=budget,
    )


def feature_settings(
    conn, on_date: str, *, config: ConfigBundle | None = None,
) -> FeatureSettings:
    """Resolve every feature setting for a date from the stored overrides and defaults.

    The adapter half of `features_from_documents`: it reads the profile row, the settings
    registry and (unless one is injected) the YAML documents, then delegates. A caller that
    already holds the documents passes `config` and no file is read.
    """
    from strength_coach.prescribe.gather import load_config_bundle
    from strength_coach.prescribe.volume_budget import BudgetConfig

    row = latest(conn, on_date)
    overrides = row["overrides"] if row else {}
    values = resolved_registry(overrides)
    config = config or load_config_bundle()
    budget = BudgetConfig.from_document(
        config.volume,
        config.volume_indirect,
        profile_budget=budget_overrides(conn, on_date),
        profile_top_up=top_up_values(values),
        patterns_document=config.patterns,
    )
    return features_from_documents(
        values,
        overrides,
        config,
        profile_id=row["profile_id"] if row else None,
        budget=budget,
    )

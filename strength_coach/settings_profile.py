"""Settings profile: append-only overrides and prescription snapshots.

The Rust core decides which saved row applies, fills in the defaults and checks every value
(`core_config`). This module stores the rows, asks for the confirmations a save needs, and turns
the core's answer into the objects the features use.
"""

from __future__ import annotations

import copy
import datetime as dt
import hashlib
import json
from collections.abc import Generator, Mapping
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

from strength_coach import core_config, settings_registry
from strength_coach.domain.load_adjustment import FactorBand, LoadAdjustmentConfig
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
from strength_coach.store import repositories

if TYPE_CHECKING:
    from strength_coach.prescribe.volume_budget import BudgetConfig


def _loads(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    data = json.loads(value)
    if not isinstance(data, dict):
        raise ValueError("settings_profile overrides must be an object")
    return data


def latest(
    conn, on_date: str, *, reach: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The saved row in force on a date, with its changes in their current form."""
    return _saved_row(conn, core_config.for_connection(conn, on_date, reach=reach))


def _saved_row(conn, config: core_config.CoreConfig) -> dict[str, Any] | None:
    if config.profile_id is None:
        return None
    row = repositories.settings_profile_row(conn, config.profile_id)
    return {
        "profile_id": config.profile_id,
        "effective_from": config.effective_from,
        "overrides": copy.deepcopy(dict(config.overrides)),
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


def resolved_registry(overrides: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Every setting with these changes applied; raises when one is not valid."""
    return dict(core_config.for_overrides(overrides).values)


def budget_overrides(conn, on_date: str) -> dict[str, Any]:
    return budget_changes(core_config.for_connection(conn, on_date).overrides)


def budget_changes(overrides: Mapping[str, Any]) -> dict[str, Any]:
    """The saved changes of the volume budget, as the core returned them."""
    return copy.deepcopy(dict(overrides.get("budget") or {}))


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
    # Read through the core this save asks for: the saved path may be the one being corrected.
    reach = {
        key: requested.get(key)
        for key in (core_config.CLI_PATH_KEY, core_config.TIMEOUT_KEY)
        if reset or key in requested or key in (unset or [])
    }
    with _through_requested_core(reach):
        current = latest(conn, day, reach=reach)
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
    merged = {} if reset or current is None else dict(current["overrides"])
    before = resolved_registry(merged)
    for key in unset or []:
        merged.pop(str(key), None)
    merged.update(requested)
    by_key = settings_registry.BY_KEY
    guarded = sorted(
        key for key in merged
        if key in by_key and by_key[key].classification == "guarded_safety"
    )
    try:
        # A change that still needs a confirmation is only read, so a wrong value is named first.
        with _through_requested_core(reach):
            checked = (
                core_config.check_save(conn, merged, day, guarded_confirmed=guard_confirmed)
                if guard_confirmed or not guarded
                else core_config.for_overrides(merged)
            )
        if "budget" in checked.overrides:
            _check_budget(checked)
    except core_config.CoreConfigError as exc:
        if exc.problems:
            raise ValueError(str(exc)) from exc
        raise
    after = checked.values
    if (
        not bool(before.get("resolver.enabled"))
        and bool(after.get("resolver.enabled"))
        and not resolver_enable_confirmed
    ):
        raise ValueError(
            "resolver.enabled requires explicit confirmation; pass "
            "resolver_enable_confirmed / --resolver-enable-confirm"
        )
    if guarded and not guard_confirmed:
        raise ValueError("guarded settings require confirmation: " + ", ".join(guarded))
    if guarded and not (reason or "").strip():
        raise ValueError("guarded settings require a reason")
    profile_id = repositories.append_settings_profile(
        conn, effective_from=day, overrides=dict(checked.overrides), reason=(reason or None),
    )
    core_config.remember_save(conn, checked, profile_id)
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


@contextmanager
def _through_requested_core(reach: Mapping[str, Any]) -> Generator[None]:
    """A new path or time limit that does not work is the athlete's to correct.

    Any other core that cannot run is a server fault.
    """
    try:
        yield
    except core_config.CoreConfigError as exc:
        if exc.problems or not reach:
            raise
        raise ValueError(f"{next(iter(reach))}: {exc.cause}. Nothing was saved.") from exc


def _check_budget(checked: core_config.CoreConfig) -> None:
    """Check the budget settings that only the flag-off resolver reads (issue #156)."""
    from strength_coach.prescribe.volume_budget import BudgetConfig

    BudgetConfig.for_config(checked)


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

    config = core_config.for_connection(conn, on_date)
    row = _saved_row(conn, config)
    budget: dict[str, Any] = {}
    if not config.policy_errors:
        budget_config = BudgetConfig.for_config(config)
        budget = budget_snapshot(budget_config)
        # The band bounds the column the engine plans against; a policy override can change it.
        budget["high_band"] = budget_config.high_band(
            str(config.values["volume.ledger.set_accounting"])
        )
    return {
        "profile_id": row["profile_id"] if row else None,
        "effective_from": row["effective_from"] if row else None,
        "reason": row["reason"] if row else None,
        "overrides": row["overrides"] if row else {},
        "resolved": dict(config.values),
        "budget": budget,
        # Settings that contradict each other. The values stay readable so they can be corrected.
        "problems": [asdict(problem) for problem in config.policy_errors],
        "history": history(conn),
    }


def snapshot_prescription(conn, prescription_id: str, on_date: str) -> None:
    from strength_coach.prescribe.volume_budget import BudgetConfig

    if repositories.prescription_profile(conn, prescription_id) is not None:
        return
    config = core_config.for_connection(conn, on_date)
    settings = {
        "registry": dict(config.values),
        "budget": budget_snapshot(BudgetConfig.for_config(config)),
    }
    encoded = json.dumps(settings, sort_keys=True, default=str)
    repositories.append_prescription_profile(
        conn,
        prescription_id=prescription_id,
        profile_id=config.profile_id,
        settings=settings,
        config_hash=hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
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
    #: The one injury policy: regions, ceilings and flare levels with the saved changes applied.
    injuries: injury_signal_feature.InjuryConfig
    vbt: vbt_settings_feature.VbtSettings
    decay: decay_feature.DecayConfig
    continuity: continuity_feature.CalibrationConfig
    fatigue: fatigue_feature.ModelConfig
    warmup: warmup_feature.WarmupConfig
    guard: guard_feature.RecoveryGuardConfig
    minimum_session: minimum_session_feature.MinimumSessionConfig
    budget: BudgetConfig


def _injuries(policy: Mapping[str, Any]) -> injury_signal_feature.InjuryConfig:
    def link(clauses: Mapping[str, Any]) -> injury_signal_feature.ExerciseLink:
        return injury_signal_feature.ExerciseLink(
            **{name: tuple(listed) for name, listed in clauses.items()}
        )

    regions = {
        region["region"]: injury_signal_feature.RegionRule(**{
            **region,
            "direct": link(region["direct"]),
            "indirect": link(region["indirect"]),
            "irritants": link(region["irritants"]),
        })
        for region in policy["regions"]
    }
    return injury_signal_feature.InjuryConfig(
        **{**policy, "regions": MappingProxyType(regions)}
    )


def _load_adjustment(policy: Mapping[str, Any]) -> LoadAdjustmentConfig:
    return LoadAdjustmentConfig(**{
        **policy,
        "factor_bands": tuple(FactorBand(**band) for band in policy["factor_bands"]),
        "lift_weights": dict(policy["lift_weights"]),
        "lift_corroborating": tuple(policy["lift_corroborating"]),
    })


def features_from_policies(
    policies: Mapping[str, Any], *, budget: BudgetConfig, profile_id: int | None = None,
) -> FeatureSettings:
    """Fill the feature dataclasses from the core's resolved policies. It decides nothing."""
    undulation = dict(policies["undulation"])
    maximal_hinge_allowed = undulation.pop("maximal_hinge_allowed")
    deload, volume, thresholds = policies["deload"], policies["volume"], policies["thresholds"]
    vbt, warmup, guard = policies["vbt"], policies["warmup"], policies["guard"]
    minimum_session, spinal = policies["minimum_session"], policies["spinal"]
    return FeatureSettings(
        profile_id=profile_id,
        undulation=undulation_feature.Undulation(**{
            **undulation,
            # JSON keys are text; the schedule counts weeks.
            "weeks": {int(week): dict(row) for week, row in undulation["weeks"].items()},
        }),
        maximal_hinge_allowed=maximal_hinge_allowed,
        spinal_cap=spinal["cap"],
        spinal_costs=dict(spinal["costs"]),
        spinal_set_factors=[dict(band) for band in spinal["set_factors"]],
        spinal_intensity_factors=[dict(band) for band in spinal["intensity_factors"]],
        deload=deload_feature.DeloadConfig(**{
            **deload, "local_scope_confidences": tuple(deload["local_scope_confidences"]),
        }),
        volume=volume_feature.VolumeConfig(**{
            **volume,
            "landmarks": {
                group: (row[0], row[1], row[2], row[3])
                for group, row in volume["landmarks"].items()
            },
            "ledger_keys": tuple(volume["ledger_keys"]),
            "managed_keys": tuple(volume["managed_keys"]),
        }),
        thresholds=Thresholds(**{
            **thresholds, "load_adjustment": _load_adjustment(thresholds["load_adjustment"]),
        }),
        injuries=_injuries(policies["injuries"]),
        vbt=vbt_settings_feature.VbtSettings(**{
            **vbt, "unreliable_exercises": tuple(vbt["unreliable_exercises"]),
        }),
        decay=decay_feature.DecayConfig(**policies["decay"]),
        continuity=continuity_feature.CalibrationConfig(**policies["continuity"]),
        fatigue=fatigue_feature.ModelConfig(**policies["fatigue"]),
        warmup=warmup_feature.WarmupConfig(**{
            **warmup, "percents": tuple(warmup["percents"]), "reps": tuple(warmup["reps"]),
        }),
        guard=guard_feature.RecoveryGuardConfig(**{
            **guard,
            "windows": dict(guard["windows"]),
            "patterns": guard_feature.GuardPatterns(
                axial=tuple(guard["patterns"]["axial"]), upper=tuple(guard["patterns"]["upper"]),
            ),
            "qualifying": guard_feature.QualifyingSet(**guard["qualifying"]),
        }),
        minimum_session=minimum_session_feature.MinimumSessionConfig(**{
            **minimum_session, "targets_minutes": tuple(minimum_session["targets_minutes"]),
        }),
        budget=budget,
    )


def feature_settings(conn, on_date: str) -> FeatureSettings:
    """Every feature setting for a date, from the configuration the core resolved."""
    from strength_coach.prescribe.volume_budget import BudgetConfig

    config = core_config.for_connection(conn, on_date)
    return features_from_policies(
        config.policies, budget=BudgetConfig.for_config(config), profile_id=config.profile_id,
    )

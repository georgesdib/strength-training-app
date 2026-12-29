"""Weekly volume budget: target, projection, allocation and feasibility.

`plan_session()` is the read-only preview that `report()` renders; it changes nothing. The engine
changes items through `apply()`, which allocates per group under `MOD-VOL-003`, and the drop
branch (`MOD-VOL-005`) replaces the session template through `plan_drop()` before the engine
builds items. Both are live in strength_coach/prescribe/engine.py; the design is in
docs/archive/VOLUME-MODULATION-PLAN.md.

It lives in prescribe because it needs the session templates and the rolling schedule; the
features layer may not import those. The weekly target is explicit config, pinned to the
six-session template average by tests/test_volume_budget.py, so a template change fails loudly
instead of silently moving the dose.
"""

from __future__ import annotations

import copy
import datetime as dt
import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from strength_coach.features import volume as volume_feature
from strength_coach.prescribe import generated as generated_snapshot
from strength_coach.prescribe import schedule, templates
from strength_coach.prescribe.store_view import DocumentView, StoreView
from strength_coach.store import repositories
from strength_coach.utils import config_io, exercises, pattern_registry

# The ledger's ordered target/managed key lists are structural YAML policy
# (`ledger.keys`/`ledger.managed_keys` in config/volume.v1.yaml, issue #98
# PR 4), parsed fail-fast by `volume_feature.parse_ledger_keys` and carried on
# VolumeConfig/BudgetConfig. There is deliberately no compiled copy here: the
# managed keys have MEV/MAV/MRV landmarks and are managed by the budget;
# erector and power work are fixed template doses, included in the weekly
# total and the session cap but never trimmed or topped up.

DEFAULT_TARGET = {
    "squat": 7.5, "hinge": 4.5, "hinge_unilateral": 3.0, "hip_extension": 3.0,
    "knee_flexion": 6.0, "horizontal_push": 9.0, "horizontal_pull": 9.0,
    "vertical_push": 3.0, "vertical_pull": 4.5, "core": 6.0,
    "erector_extension": 3.0, "power_jump": 9.0,
}
DEFAULT_CAPS = {
    "squat": 8, "hinge": 6, "hinge_unilateral": 5, "hip_extension": 4,
    "knee_flexion": 4, "horizontal_push": 8, "horizontal_pull": 8,
    "vertical_push": 5, "vertical_pull": 5, "core": 6,
}

# Matches the minimum-session planner's set cost. It is a planning estimate, not the clock.
DEFAULT_COMPENSATION_SIMILARITY = {
    "squat": {"hinge": 0.7, "horizontal_push": 0.2},
    "hinge": {"squat": 0.7, "horizontal_push": 0.2},
    "horizontal_push": {"squat": 0.2, "hinge": 0.2, "horizontal_pull": 0.3},
    "horizontal_pull": {"horizontal_push": 0.3},
}

DEFAULT_COMPENSATION_SLOTS = {
    "squat": (
        {"exercise_id": "dumbbell_bench_press", "group": "horizontal_push", "sets": 3},
        {"exercise_id": "rdl", "group": "hinge", "sets": 3},
    ),
    "bench_squat": (
        {"exercise_id": "rdl", "group": "hinge", "sets": 3},
        {"exercise_id": "dumbbell_bench_press", "group": "horizontal_push", "sets": 3},
    ),
    "hinge": (
        {"exercise_id": "dumbbell_bench_press", "group": "horizontal_push", "sets": 3},
    ),
    "bench_hinge": (
        {"exercise_id": "dumbbell_bench_press", "group": "horizontal_push", "sets": 3},
        {"exercise_id": "rdl", "group": "hinge", "sets": 3},
    ),
}

DEFAULT_DROP_SLOTS = {
    "horizontal_push": (
        {"exercise_id": "dumbbell_bench_press", "sets": 3},
        {"exercise_id": "incline_db_bench_press", "sets": 3},
    ),
    "hinge": ({"exercise_id": "rdl", "sets": 3},),
    "horizontal_pull": (
        {"exercise_id": "dumbbell_chest_supported_row", "sets": 3},
        {"exercise_id": "dumbbell_row", "sets": 3},
    ),
    "vertical_pull": (
        {"exercise_id": "pull_up", "sets": 3, "load_source": "bodyweight"},
        {"exercise_id": "lat_pulldown", "sets": 3},
    ),
    "vertical_push": ({"exercise_id": "landmine_press", "sets": 3},),
    "core": (
        {"exercise_id": "ab_wheel", "sets": 3, "load_source": "bodyweight"},
        {"exercise_id": "hanging_leg_raise", "sets": 3, "load_source": "bodyweight"},
    ),
    "hinge_unilateral": ({"exercise_id": "single_leg_db_rdl", "sets": 3},),
}

SESSION_TYPES = ("squat", "hinge", "bench_squat", "bench_hinge")

SET_SECONDS = 30

# A set removed by one of these is a safety/recovery cut and must not be re-added.
SAFETY_REFS = frozenset({"MOD-FAT-001", "MOD-DELOAD-001", "MOD-SPINE-001"})


def _deep_merge(base: dict, extra: dict) -> None:
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value


def _plain_copy(value: Any) -> Any:
    """Copy a document into plain mutable containers.

    An injected document is frozen (mappings are read-only proxies), so a merge into it would
    raise. Copying through plain `dict`/`list` also means the caller's document is never mutated.
    """
    if isinstance(value, Mapping):
        return {str(key): _plain_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain_copy(item) for item in value]
    return value


@dataclass(frozen=True)
class BudgetConfig:
    """Volume targets, adjustment limits, and source settings for session budgeting."""

    enabled: bool = False
    set_accounting: str = "hard"
    indirect_by_group: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    weekly_target: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_TARGET))
    weekly_total: float | None = None
    weekly_target_effective: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_TARGET))
    weekly_total_effective: float | None = None
    main_lift_floor: int = 2
    compensation_enabled: bool = False
    compensation_apply: bool = False
    compensation_floor: float = 0.1
    compensation_similarity: Mapping[str, Mapping[str, float]] = field(
        default_factory=lambda: {
            key: dict(row) for key, row in DEFAULT_COMPENSATION_SIMILARITY.items()
        }
    )
    compensation_slots: Mapping[str, tuple[Mapping[str, Any], ...]] = field(
        default_factory=lambda: {
            key: tuple(dict(entry) for entry in entries)
            for key, entries in DEFAULT_COMPENSATION_SLOTS.items()
        }
    )
    drop_enabled: bool = True
    drop_competition_confirm_days: int = 7
    drop_max_slots_per_group: int = 1
    drop_technique_minutes: int = 30
    drop_slots: Mapping[str, tuple[Mapping[str, Any], ...]] = field(
        default_factory=lambda: {
            key: tuple(dict(entry) for entry in entries)
            for key, entries in DEFAULT_DROP_SLOTS.items()
        }
    )
    trim_enabled: bool = True
    top_up_enabled: bool = True
    band_min: float = 1.0
    min_accessory_sets: int = 1
    allow_main_top_up: bool = False
    top_up_max_sets_per_item_accessory: int = 5
    top_up_max_sets_per_item_main: int = 5
    set_seconds: float = SET_SECONDS
    session_cap_total: int = 30
    session_cap_pattern: Mapping[str, int] = field(default_factory=lambda: dict(DEFAULT_CAPS))
    tolerance: float = 0.10
    warmup_estimate_minutes: float = 5.0
    #: Pattern -> volume target key mapping from the pattern registry
    #: document (issue #113 stage 2), carried so document builds never
    #: re-read the config directory for a volume key.
    # compare=False: derived from the patterns document, snapshotted
    # separately; equality is about the budget policy.
    pattern_volume_keys: Mapping[str, str] = field(
        default_factory=dict, compare=False, repr=False
    )
    #: Ordered ledger groups from YAML `ledger.keys`/`ledger.managed_keys`
    #: (issue #98 PR 4): required structural policy, no code default. The
    #: target/cap/compensation/drop maps below are validated against them.
    ledger_keys: tuple[str, ...] = field(kw_only=True)
    managed_keys: tuple[str, ...] = field(kw_only=True)
    source_path: Path = Path()

    def total_target(self) -> float:
        # A total is never an input: it is always the sum of the per-group targets.
        return sum(float(value) for value in self.weekly_target.values())

    def top_up_cap(self, row: Mapping[str, Any]) -> int:
        return (self.top_up_max_sets_per_item_main if row.get("essential")
                else self.top_up_max_sets_per_item_accessory)

    def top_up_eligible(self, row: Mapping[str, Any]) -> bool:
        return not row.get("essential") or self.allow_main_top_up

    def targets_for(self, accounting: str) -> Mapping[str, float]:
        if accounting == "effective":
            return self.weekly_target_effective
        return self.weekly_target

    def total_for(self, accounting: str) -> float:
        return sum(float(value) for value in self.targets_for(accounting).values())

    def high_band(self, accounting: str | None = None) -> float:
        """Upper tolerance band for the column the budget plans against.

        The hard and effective columns differ by the configured indirect credit, so a band
        derived from the wrong column sits below the target it is meant to bound. Callers pass
        the resolved accounting when a profile override changes it.
        """
        basis = accounting or self.set_accounting
        return round(self.total_for(basis) * (1.0 + self.tolerance), 1)

    def as_config_dict(self) -> dict[str, Any]:
        """The YAML-shaped budget block, for a validated settings panel."""
        return {
            "enabled": self.enabled,
            "weekly_total": self.total_target(),
            "weekly_target": {str(k): float(v) for k, v in self.weekly_target.items()},
            "weekly_total_effective": sum(
                float(v) for v in self.weekly_target_effective.values()
            ),
            "weekly_target_effective": {
                str(k): float(v) for k, v in self.weekly_target_effective.items()
            },
            "main_lift_floor": self.main_lift_floor,
            "trim_enabled": self.trim_enabled,
            "top_up_enabled": self.top_up_enabled,
            "session_cap": {
                "total": self.session_cap_total,
                "per_pattern": {
                    str(k): int(v) for k, v in self.session_cap_pattern.items()
                },
            },
            "tolerance": self.tolerance,
            "band_min": self.band_min,
            "min_accessory_sets": self.min_accessory_sets,
            "top_up_max_sets_per_item_accessory": self.top_up_max_sets_per_item_accessory,
            "top_up_max_sets_per_item_main": self.top_up_max_sets_per_item_main,
            "set_seconds": self.set_seconds,
            "warmup_estimate_minutes": self.warmup_estimate_minutes,
            "compensation": {
                "enabled": self.compensation_enabled,
                "apply": self.compensation_apply,
                "floor": self.compensation_floor,
                "similarity": {
                    str(group): {str(k): float(v) for k, v in row.items()}
                    for group, row in self.compensation_similarity.items()
                },
                "slots": {
                    str(session): [dict(entry) for entry in entries]
                    for session, entries in self.compensation_slots.items()
                },
            },
            "drop": {
                "enabled": self.drop_enabled,
                "competition_confirm_days": self.drop_competition_confirm_days,
                "max_slots_per_group": self.drop_max_slots_per_group,
                "technique_minutes": self.drop_technique_minutes,
                "slots": {
                    str(group): [dict(entry) for entry in entries]
                    for group, entries in self.drop_slots.items()
                },
            },
        }

    @staticmethod
    def _parse_targets(
        body: Mapping[str, Any], ledger_keys: tuple[str, ...]
    ) -> tuple[dict[str, float], float, dict[str, float], float]:
        """Parse and validate the configured and effective weekly targets.

        ``weekly_total`` is derived from the per-target values; a profile version that still
        carries a total is ignored rather than validated.
        """
        targets = {
            str(key): float(value)
            for key, value in (body.get("weekly_target") or DEFAULT_TARGET).items()
        }
        unknown = sorted(set(targets) - set(ledger_keys))
        missing = sorted(set(ledger_keys) - set(targets))
        if unknown or missing:
            raise ValueError(
                f"volume budget weekly_target: unknown {unknown}, missing {missing}"
            )
        if any(value < 0 for value in targets.values()):
            raise ValueError("volume budget targets must be non-negative")
        effective_targets = {
            str(key): float(value)
            for key, value in (body.get("weekly_target_effective") or targets).items()
        }
        if set(effective_targets) != set(ledger_keys):
            raise ValueError("volume budget effective targets must cover every target key")
        if any(value < 0 for value in effective_targets.values()):
            raise ValueError("volume budget effective targets must be non-negative")
        # A total is derived, never read from the file or the profile. Old profile versions
        # may still contain weekly_total keys; they are ignored rather than validated.
        effective_total = sum(effective_targets.values())
        return targets, sum(targets.values()), effective_targets, effective_total

    @staticmethod
    def _parse_compensation(body: Mapping[str, Any], managed_keys: tuple[str, ...]):
        """Parse the compensation slot definition and its similarity matrix."""
        comp = body.get("compensation") or {}
        comp_enabled = bool(comp.get("enabled", False))
        comp_apply = bool(comp.get("apply", False))
        comp_floor = float(comp.get("floor", 0.1))
        if not 0.0 <= comp_floor <= 1.0:
            raise ValueError("volume budget compensation floor must be between 0 and 1")
        similarity: dict[str, dict[str, float]] = {}
        for group, row in (comp.get("similarity") or DEFAULT_COMPENSATION_SIMILARITY).items():
            if group not in managed_keys:
                raise ValueError(f"volume budget compensation unknown group {group!r}")
            similarity[str(group)] = {}
            for other, value in (row or {}).items():
                if other not in managed_keys:
                    raise ValueError(
                        f"volume budget compensation unknown group {other!r}"
                    )
                number = float(value)
                if not 0.0 <= number <= 1.0:
                    raise ValueError("compensation similarity must be between 0 and 1")
                similarity[str(group)][str(other)] = number
        slots: dict[str, tuple[dict[str, Any], ...]] = {}
        for session, entries in (comp.get("slots") or DEFAULT_COMPENSATION_SLOTS).items():
            if session not in SESSION_TYPES:
                raise ValueError(f"volume budget compensation unknown session {session!r}")
            parsed: list[dict[str, Any]] = []
            for entry in entries:
                group = str(entry["group"])
                if group not in managed_keys:
                    raise ValueError(f"compensation slot unknown group {group!r}")
                sets = int(entry["sets"])
                if sets < 1:
                    raise ValueError("compensation slot sets must be positive")
                load_source = str(entry.get("load_source", "double_progression"))
                if load_source not in templates.LOAD_SOURCES:
                    raise ValueError(
                        f"compensation load_source {load_source!r} is not supported"
                    )
                parsed.append({
                    "exercise_id": str(entry["exercise_id"]),
                    "group": group,
                    "sets": sets,
                    "reps_low": int(entry.get("reps_low", 8)),
                    "reps_high": int(entry.get("reps_high", 12)),
                    "rir_low": int(entry.get("rir_low", 2)),
                    "rir_high": int(entry.get("rir_high", 3)),
                    "rest_s": int(entry.get("rest_s", 90)),
                    "load_source": load_source,
                })
            if not parsed:
                raise ValueError(f"compensation slot for {session!r} is empty")
            slots[str(session)] = tuple(parsed)
        return comp_enabled, comp_apply, comp_floor, similarity, slots

    @staticmethod
    def _parse_drop(body: Mapping[str, Any], managed_keys: tuple[str, ...]):
        """Parse the competition-volume-drop configuration."""
        drop = body.get("drop") or {}
        drop_enabled = bool(drop.get("enabled", True))
        drop_days = int(drop.get("competition_confirm_days", 7))
        drop_max = int(drop.get("max_slots_per_group", 1))
        drop_minutes = int(drop.get("technique_minutes", 30))
        if not 0 <= drop_days <= 28 or drop_max < 1 or drop_minutes <= 0:
            raise ValueError("volume budget drop settings are invalid")
        drop_slots: dict[str, tuple[dict[str, Any], ...]] = {}
        for group, entries in (drop.get("slots") or DEFAULT_DROP_SLOTS).items():
            if group not in managed_keys:
                raise ValueError(f"volume budget drop unknown group {group!r}")
            parsed_drop: list[dict[str, Any]] = []
            for entry in entries:
                sets = int(entry["sets"])
                if sets < 1:
                    raise ValueError("drop slot sets must be positive")
                load_source = str(entry.get("load_source", "double_progression"))
                if load_source not in templates.LOAD_SOURCES:
                    raise ValueError(f"drop load_source {load_source!r} is not supported")
                parsed_drop.append({
                    "exercise_id": str(entry["exercise_id"]),
                    "sets": sets,
                    "reps_low": int(entry.get("reps_low", 8)),
                    "reps_high": int(entry.get("reps_high", 12)),
                    "rir_low": int(entry.get("rir_low", 2)),
                    "rir_high": int(entry.get("rir_high", 3)),
                    "rest_s": int(entry.get("rest_s", 90)),
                    "load_source": load_source,
                })
            if not parsed_drop:
                raise ValueError(f"drop slot for {group!r} is empty")
            drop_slots[str(group)] = tuple(parsed_drop)
        return drop_enabled, drop_days, drop_max, drop_minutes, drop_slots

    @staticmethod
    def _parse_limits(body: Mapping[str, Any], managed_keys: tuple[str, ...]):
        """Parse the budget's remaining limits, tolerances and session caps."""
        band_min = float(body.get("band_min", 1.0))
        if band_min < 0:
            raise ValueError("volume budget band_min must be non-negative")
        min_sets = int(body.get("min_accessory_sets", 1))
        max_sets = int(body.get("top_up_max_sets_per_item_accessory", 5))
        max_main = int(body.get("top_up_max_sets_per_item_main", 5))
        if min_sets < 1 or max_sets < 1 or max_main < 1 or min_sets > max_sets:
            raise ValueError(
                "volume budget accessory set bounds must be positive and ordered"
            )
        set_seconds = float(body.get("set_seconds", SET_SECONDS))
        if set_seconds <= 0:
            raise ValueError("volume budget set_seconds must be positive")
        cap = body.get("session_cap") or {}
        per_pattern = {
            str(key): int(value)
            for key, value in (cap.get("per_pattern") or DEFAULT_CAPS).items()
        }
        unknown_caps = sorted(set(per_pattern) - set(managed_keys))
        missing_caps = sorted(set(managed_keys) - set(per_pattern))
        if unknown_caps or missing_caps:
            raise ValueError(
                f"volume budget session_cap: unknown {unknown_caps}, missing {missing_caps}"
            )
        if any(value <= 0 for value in per_pattern.values()):
            raise ValueError("volume budget per-pattern caps must be positive")
        total_cap = int(cap.get("total", 30))
        if total_cap <= 0:
            raise ValueError("volume budget total cap must be positive")
        tolerance = float(body.get("tolerance", 0.10))
        if not 0.0 <= tolerance <= 1.0:
            raise ValueError("volume budget tolerance must be between 0 and 1")
        warmup = float(body.get("warmup_estimate_minutes", 5.0))
        if warmup < 0:
            raise ValueError("volume budget warm-up estimate must be non-negative")
        return (
            band_min, min_sets, max_sets, max_main, set_seconds, per_pattern, total_cap, tolerance,
            warmup,
        )

    @classmethod
    def from_document(
        cls,
        raw: Mapping[str, Any] | None,
        indirect_raw: Mapping[str, Any] | None = None,
        *,
        source: Path | None = None,
        profile_budget: Mapping[str, Any] | None = None,
        profile_top_up: Mapping[str, Any] | None = None,
        patterns_document: Mapping[str, Any] | None = None,
    ) -> BudgetConfig:
        """Build the budget from an already-parsed volume document.

        The core-boundary path uses this: the volume document and the profile overlay are both
        input, so the engine never reads a file or the settings profile. `load` delegates here so
        the two paths cannot validate differently.

        The document is copied before the profile overlay is merged because the caller's copy may
        be immutable and may be shared with other readers.
        """
        document = _plain_copy(raw or {})
        if profile_budget:
            _deep_merge(document.setdefault("budget", {}), _plain_copy(profile_budget))
        body = document.get("budget") or {}
        top_up = dict(document.get("top_up") or {})
        if profile_top_up:
            top_up.update(dict(profile_top_up))
        if "allow_main_top_up" not in top_up or top_up["allow_main_top_up"] is None:
            raise ValueError("volume config missing required key: top_up.allow_main_top_up")
        allow_main_top_up = bool(top_up["allow_main_top_up"])
        ledger_keys, managed_keys = volume_feature.parse_ledger_keys(document)
        targets, _total, effective_targets, effective_total = cls._parse_targets(
            body, ledger_keys
        )
        direct_total = sum(targets.values())
        floor = int(body.get("main_lift_floor", 2))
        if floor < 1:
            raise ValueError("volume budget main_lift_floor must be at least 1")
        (
            comp_enabled, comp_apply, comp_floor, similarity, slots,
        ) = cls._parse_compensation(body, managed_keys)
        (
            drop_enabled, drop_days, drop_max, drop_minutes, drop_slots,
        ) = cls._parse_drop(body, managed_keys)
        (
            band_min, min_sets, max_top_up_accessory, max_top_up_main, set_seconds,
            per_pattern, total_cap, tolerance, warmup,
        ) = cls._parse_limits(body, managed_keys)
        return cls(
            enabled=bool(body.get("enabled", False)),
            set_accounting=str((body.get("ledger") or {}).get("set_accounting", "hard")),
            indirect_by_group={
                str(group): {str(target): float(weight) for target, weight in (targets or {}).items()}
                for group, targets in ((indirect_raw or {}).get("by_group") or {}).items()
            },
            weekly_target=targets,
            weekly_total=direct_total,
            weekly_target_effective=effective_targets,
            weekly_total_effective=effective_total,
            main_lift_floor=floor,
            compensation_enabled=comp_enabled,
            compensation_apply=comp_apply,
            compensation_floor=comp_floor,
            compensation_similarity=similarity,
            compensation_slots=slots,
            drop_enabled=drop_enabled,
            drop_competition_confirm_days=drop_days,
            drop_max_slots_per_group=drop_max,
            drop_technique_minutes=drop_minutes,
            drop_slots=drop_slots,
            trim_enabled=bool(body.get("trim_enabled", True)),
            top_up_enabled=bool(body.get("top_up_enabled", True)),
            band_min=band_min,
            min_accessory_sets=min_sets,
            allow_main_top_up=allow_main_top_up,
            top_up_max_sets_per_item_accessory=max_top_up_accessory,
            top_up_max_sets_per_item_main=max_top_up_main,
            set_seconds=set_seconds,
            session_cap_total=total_cap,
            session_cap_pattern=per_pattern,
            tolerance=tolerance,
            warmup_estimate_minutes=warmup,
            pattern_volume_keys=(
                pattern_registry.volume_keys_from_document(patterns_document)
                if patterns_document is not None
                else {}
            ),
            ledger_keys=ledger_keys,
            managed_keys=managed_keys,
            source_path=source or Path(),
        )

    @classmethod
    def load(
        cls, path: str | Path | None = None, *,
        conn=None, on_date: str | None = None,
        profile_budget: Mapping[str, Any] | None = None,
        profile_top_up: Mapping[str, Any] | None = None,
    ) -> BudgetConfig:
        """Load the volume budget from config, then apply the stored profile overlay.

        The base document is copied before merges because the parsed YAML is shared. A
        profile's budget overrides are merged into ``budget`` only; each section is then
        validated by its parser so a malformed value fails at load, not mid-build.
        """
        base_raw, source = config_io.load_yaml("volume", path)
        # Copied: the profile overrides below are merged into this document, and the parsed
        # file is shared with every other caller.
        raw = copy.deepcopy(base_raw) or {}
        overlay = source.with_name("volume.local.yaml")
        if overlay.is_file():
            overlay_raw, _overlay_source = config_io.load_yaml("volume", overlay)
            _deep_merge(raw, overlay_raw or {})
        if profile_budget is None and conn is not None and on_date is not None:
            from strength_coach.settings_profile import budget_overrides
            profile_budget = budget_overrides(conn, on_date)
        if profile_top_up is None and conn is not None and on_date is not None:
            from strength_coach.settings_profile import top_up_overrides
            profile_top_up = top_up_overrides(conn, on_date)
        indirect_raw, _indirect_source = config_io.load_optional_yaml("volume_indirect")
        patterns_raw, _patterns_source = config_io.load_optional_yaml("patterns")
        return cls.from_document(
            raw, indirect_raw, source=source, profile_budget=profile_budget,
            profile_top_up=profile_top_up, patterns_document=patterns_raw or None,
        )


def week_bounds(on_date: str) -> tuple[str, str]:
    """ISO week (Monday-Sunday) containing the date."""
    day = dt.date.fromisoformat(str(on_date))
    start = day - dt.timedelta(days=day.weekday())
    end = start + dt.timedelta(days=6)
    return start.isoformat(), end.isoformat()


def active_injury_volume_keys(
    signal: Any, taxonomy: Any = None, keys: Mapping[str, str] | None = None,
    *, managed_keys: Iterable[str],
) -> dict[str, str]:
    """Volume-pattern keys that must not receive *added* sets while a region is active.

    Direct links only. A lift may load a region indirectly and still be trained, but an active
    region must not have its weekly volume raised: the load ceiling and MOD-BACK-001 control
    effort and erector dose, never the set count. The weekly budget's top-up and the under-MEV
    progression both read this map and skip a blocked pattern (DEC-INJURY-12); *trimming* a
    pattern is still allowed.

    The low back is included here, unlike the load ceiling: this lever adds volume, which is
    exactly what an active back should not receive.

    Returns pattern key -> the region that blocks it. Deterministic: the signal preserves
    configuration order, so the first active region naming a key wins. Shared by the Python
    engine and the Rust exporter (issue #96); `taxonomy` lets the exporter resolve pattern
    keys against the same taxonomy it exports.
    """
    from strength_coach.features import injury_signal as injury_signal_feature

    blocked: dict[str, str] = {}
    for region in signal.regions:
        if region.status != injury_signal_feature.STATUS_ACTIVE:
            continue
        for exercise_id in region.direct_exercises:
            if str(exercise_id).startswith("pattern:"):
                key = volume_feature.volume_target_key(str(exercise_id).split(":", 1)[1], keys=keys)
            else:
                key = pattern_key(str(exercise_id), taxonomy, keys)
            if key and str(key) in managed_keys:
                blocked.setdefault(str(key), region.region)
    return blocked


def pattern_key(
    exercise_id: str,
    taxonomy: Mapping[str, Any] | exercises.Taxonomy | None = None,
    keys: Mapping[str, str] | None = None,
) -> str | None:
    tax = taxonomy if taxonomy is not None else exercises.taxonomy()
    entities = tax if isinstance(tax, Mapping) else tax.entities
    entity = entities.get(str(exercise_id), {}) or {}
    pattern = entity.get("pattern")
    if not pattern:
        return None
    return volume_feature.volume_target_key(str(pattern), keys=keys)


def template_rows(
    session_type: str,
    *,
    templates_body: str | None = None,
    entities: Mapping[str, Any] | None = None,
    collections_document: Mapping[str, Any] | None = None,
    patterns_document: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The session template as budget rows, one row per slot.

    Rows use each slot's default exercise: this is a read-only projection of
    the fixed-template path, not the resolver. The synthetic accessory
    session uses the same cross-template collections as the resolver shape.
    """
    if session_type == "accessory":
        from strength_coach.prescribe import minimum_session

        template = minimum_session.build_accessory_template(
            body=templates_body, entities=entities,
            collections_document=collections_document,
            patterns_document=patterns_document,
        )
    elif templates_body is not None:
        template = templates.SessionTemplate.from_document(
            session_type, templates_body,
            collections_document=collections_document,
            entities=entities,
            patterns_document=patterns_document,
        )
    else:
        template = templates.SessionTemplate.load(session_type)
    keys = (
        pattern_registry.volume_keys_from_document(patterns_document)
        if patterns_document is not None else None
    )
    return _rows_for_template(template, entities, keys)


def _blueprint_slots(template) -> list:
    """Slots the fixed-template path can emit: first alternative per choose_one group."""
    skip = {
        alternative
        for _group, alternatives in template.choose_one
        for alternative in alternatives[1:]
    }
    return [slot for slot in template.slots if slot.id not in skip]


def _rows_for_template(
    template,
    entities: Mapping[str, Any] | None = None,
    keys: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Budget rows for an already loaded session template."""
    taxonomy = entities if entities is not None else exercises.taxonomy().entities
    rows: list[dict[str, Any]] = []
    for slot in _blueprint_slots(template):
        exercise_id = slot.default_exercise or (slot.members[0] if slot.members else None)
        if exercise_id is None:
            continue
        rows.append({
            "exercise_id": str(exercise_id),
            "sets": int(slot.sets),
            "essential": bool(slot.essential),
            "rest_s": int(slot.rest_s or 0),
            "key": pattern_key(str(exercise_id), taxonomy, keys),
            "slot_id": slot.id,
        })
    return rows


def pattern_sets(
    rows: Iterable[Mapping[str, Any]],
    mapping: Mapping[str, Mapping[str, float]] | None = None,
    *,
    ledger_keys: Iterable[str],
    entities: Mapping[str, Any] | None = None,
    keys: Mapping[str, str] | None = None,
) -> dict[str, float]:
    out = {key: 0.0 for key in ledger_keys}
    for row in rows:
        key = row.get("key")
        if key is None and row.get("exercise_id"):
            key = pattern_key(str(row["exercise_id"]), entities, keys)
        sets = float(row.get("sets") or 0)
        if key in out:
            out[key] += sets
            for target, weight in (mapping or {}).get(str(key), {}).items():
                if target in out and target != key:
                    out[target] += weight * sets
    return out


def _view(conn, on_date: str) -> StoreView:
    """The read seam for a caller that still holds a connection."""
    return StoreView.from_connection(conn, on_date)


def completed_sets(
    conn, *, on_date: str, include_today: bool,
    projected: Iterable[Mapping[str, Any]] = (),
    mapping: Mapping[str, Mapping[str, float]] | None = None,
) -> dict[str, float]:
    """Working sets in the week before (or through) the date, by ledger key."""
    view = _view(conn, on_date)
    return completed_sets_from_store(
        view, on_date=on_date, include_today=include_today,
        projected=projected, mapping=mapping,
        ledger_keys=view.budget.ledger_keys,
    )


def completed_sessions(conn, *, on_date: str) -> int:
    """Completed training days in the week, not session fragments."""
    return completed_sessions_from_store(_view(conn, on_date), on_date=on_date)


def exemptions(conn, *, on_date: str) -> dict[str, int]:
    """Sets a safety rule removed this week, by ledger key."""
    view = _view(conn, on_date)
    return exemptions_from_store(
        view, on_date=on_date, ledger_keys=view.budget.ledger_keys
    )


def plan_drop(
    conn,
    on_date: str,
    session_type: str,
    *,
    config: BudgetConfig | None = None,
    confirmed: bool = False,
    projected_items: Iterable[Mapping[str, Any]] = (),
    projected_sessions: int = 0,
) -> dict[str, Any]:
    """Choose the 9c branch: technique at the high band, else a volume_fill session."""
    return plan_drop_from_store(
        _view(conn, on_date), on_date, session_type, config=config, confirmed=confirmed,
        projected_items=projected_items, projected_sessions=projected_sessions,
    )


def report(
    conn, on_date: str, *, config: BudgetConfig | None = None,
    session_type: str | None = None,
    projected_items: Iterable[Mapping[str, Any]] = (),
    session_items: Iterable[Mapping[str, Any]] = (),
    projected_sessions: int = 0,
    with_drop: bool = True,
    config_stamp: tuple[int, ...] | None = None,
) -> dict[str, Any]:
    """Read-only weekly budget for a date. Writes nothing."""
    return report_from_store(
        _view(conn, on_date), on_date, config=config, session_type=session_type,
        projected_items=projected_items, session_items=session_items,
        projected_sessions=projected_sessions, with_drop=with_drop,
        config_stamp=config_stamp,
    )


def headroom(conn, on_date: str) -> dict[str, Any]:
    """Per-pattern headroom and sessions remaining, in the one shape the advice layer reads."""
    return headroom_from_store(_view(conn, on_date), on_date)


def week_panel(
    conn,
    on_date: str,
    items,
    *,
    config: BudgetConfig | None = None,
    session_type: str | None = None,
    projected_items: Iterable[Mapping[str, Any]] = (),
    projected_sessions: int = 0,
) -> dict[str, Any]:
    """Weekly position after this session, using the same report as the engine."""
    return week_panel_from_store(
        _view(conn, on_date), on_date, items, config=config, session_type=session_type,
        projected_items=projected_items, projected_sessions=projected_sessions,
    )


def apply(
    items,
    *,
    conn,
    context,
    for_date: str,
    session_type: str,
    config: BudgetConfig | None = None,
    projected_items: Iterable[Mapping[str, Any]] = (),
    projected_sessions: int = 0,
    blocked_volume: Mapping[str, str] | None = None,
) -> tuple[tuple, tuple[str, ...], dict[str, Any]]:
    """Apply the per-group budget to a session's items. No-op unless the profile enables it."""
    return apply_from_store(
        items, store=_view(conn, for_date), context=context, for_date=for_date,
        session_type=session_type, config=config, projected_items=projected_items,
        projected_sessions=projected_sessions, blocked_volume=blocked_volume,
    )


def completed_sets_from_store(
    store: StoreView | DocumentView, *, on_date: str, include_today: bool,
    projected: Iterable[Mapping[str, Any]] = (),
    mapping: Mapping[str, Mapping[str, float]] | None = None,
    entities: Mapping[str, Any] | None = None,
    keys: Mapping[str, str] | None = None,
    ledger_keys: Iterable[str],
) -> dict[str, float]:
    """Working sets in the week before (or through) the date, by ledger key."""
    start, _ = week_bounds(on_date)
    end = str(on_date)
    if not include_today:
        end = (dt.date.fromisoformat(str(on_date)) - dt.timedelta(days=1)).isoformat()
    if start > end:
        return {key: 0.0 for key in ledger_keys}
    frame = store.clean_sets(start=start, end=end)
    out = {key: 0.0 for key in ledger_keys}
    if frame.empty:
        return out
    taxonomy = entities if entities is not None else exercises.taxonomy().entities
    working = frame[frame["is_working_set"].astype(bool)]
    for exercise_id in working["exercise_id"].astype(str):
        key = pattern_key(exercise_id, taxonomy, keys)
        if key in out:
            out[key] += 1.0
            for target, weight in (mapping or {}).get(str(key), {}).items():
                if target in out and target != key:
                    out[target] += weight
    for row in projected:
        key = pattern_key(str(row.get("exercise_id") or ""), taxonomy, keys)
        if key in out:
            sets = int(row.get("sets") or 0)
            out[key] += sets
            for target, weight in (mapping or {}).get(str(key), {}).items():
                if target in out and target != key:
                    out[target] += weight * sets
    return out


def completed_sessions_from_store(store: StoreView | DocumentView, *, on_date: str) -> int:
    """Completed training days in the week, not session fragments."""
    start, _ = week_bounds(on_date)
    frame = store.sessions(start=start, end=str(on_date))
    return 0 if frame.empty else int(frame["occurred_on"].nunique())


def exemptions_from_store(
    store: StoreView | DocumentView, *, on_date: str, ledger_keys: Iterable[str]
) -> dict[str, int]:
    start, end = week_bounds(on_date)
    out = {key: 0 for key in ledger_keys}
    for row in store.volume_exemptions(start=start, end=end):
        key = str(row["pattern"])
        if key in out:
            out[key] += int(row["sets"])
    return out


def effective_targets(
    targets: Mapping[str, float], exempt: Mapping[str, int],
    *, ledger_keys: Iterable[str],
) -> dict[str, float]:
    return {
        key: max(0.0, float(targets.get(key, 0)) - float(exempt.get(key, 0)))
        for key in ledger_keys
    }


def band(targets: Mapping[str, float], tolerance: float) -> dict[str, float]:
    total = sum(float(value) for value in targets.values())
    return {
        "total": max(0.0, tolerance * total),
        "low": total - max(0.0, tolerance * total),
        "high": total + max(0.0, tolerance * total),
    }


def projection(
    completed: Mapping[str, float],
    today: Mapping[str, float],
    future: Iterable[Mapping[str, float]],
    *, ledger_keys: Iterable[str],
) -> dict[str, float]:
    ledger_keys = tuple(ledger_keys)
    out = {key: float(completed.get(key, 0)) + float(today.get(key, 0)) for key in ledger_keys}
    for sets in future:
        for key in ledger_keys:
            out[key] += float(sets.get(key, 0))
    return out


def per_pattern_band(
    effective: Mapping[str, float], tolerance: float, minimum: float = 1.0,
    *, managed_keys: Iterable[str],
) -> dict[str, float]:
    """Per-group diagnostic band: at least `minimum` sets, otherwise the configured tolerance."""
    return {
        key: max(float(minimum), tolerance * float(effective.get(key, 0)))
        for key in managed_keys
    }


def top_up_capacity(
    rows: Sequence[Mapping[str, Any]],
    *,
    config: BudgetConfig,
    current: Mapping[str, int] | None = None,
    keys: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Top-up headroom in today's template, per managed group.

    Accessory items are preferred; essential main lifts count only when
    allow_main_top_up is on. Per-pattern and differentiated per-item caps bound it.
    """
    current_sets = dict(
        current or pattern_sets(rows, ledger_keys=config.ledger_keys, keys=keys)
    )
    out: dict[str, dict[str, Any]] = {
        key: {"sets": 0, "items": []} for key in config.managed_keys
    }
    for key in config.managed_keys:
        items = [
            row for row in rows
            if row.get("key") == key and config.top_up_eligible(row)
        ]
        if not items:
            continue
        headroom = config.session_cap_pattern.get(key, 0) - current_sets.get(key, 0)
        if headroom <= 0:
            continue
        per_item = sum(
            max(0, config.top_up_cap(row) - int(row.get("sets") or 0))
            for row in items
        )
        out[key] = {
            "sets": int(min(headroom, per_item)),
            "items": [str(row["exercise_id"]) for row in items],
        }
    return out


def per_pattern_status(
    *,
    targets: Mapping[str, float],
    effective: Mapping[str, float],
    completed: Mapping[str, float],
    projected: Mapping[str, float],
    rows: Sequence[Mapping[str, Any]],
    config: BudgetConfig,
    persistent: Mapping[str, dict[str, Any]] | None = None,
    keys: Mapping[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Read-only per-group diagnosis: week status, persistent ledger status and capacity."""
    bands = per_pattern_band(
        effective, config.tolerance, config.band_min,
        managed_keys=config.managed_keys,
    )
    capacity = top_up_capacity(rows, config=config, keys=keys)
    out: dict[str, dict[str, Any]] = {}
    for key in config.managed_keys:
        target = float(effective.get(key, 0))
        value = float(projected.get(key, 0))
        band = bands[key]
        if value < target - band:
            status = "under"
        elif value > target + band:
            status = "over"
        else:
            status = "within"
        out[key] = {
            "target": round(target, 1),
            "target_nominal": round(float(targets.get(key, 0)), 1),
            "completed": int(completed.get(key, 0)),
            "projected": round(value, 1),
            "short": round(max(0.0, target - value), 1),
            "band": round(band, 1),
            "status": status,
            "persistent": dict(persistent.get(key, {})) if persistent else None,
            "top_up_capacity": capacity[key],
        }
    return out


def feasibility(
    targets: Mapping[str, float],
    config: BudgetConfig,
    *,
    current_frequency: int,
) -> dict[str, Any]:
    managed = {key: float(targets.get(key, 0)) for key in config.managed_keys}
    total = sum(float(value) for value in targets.values())
    by_total = math.ceil(total / config.session_cap_total) if total > 0 else 0
    by_pattern = max(
        [math.ceil(value / config.session_cap_pattern[key])
         for key, value in managed.items()
         if value > 0 and config.session_cap_pattern.get(key, 0) > 0] or [0]
    )
    minimum = max(by_total, by_pattern)
    reachable = current_frequency >= minimum
    unreachable = 0.0 if reachable else max(
        0.0, total - current_frequency * config.session_cap_total
    )
    return {
        "min_sessions": minimum,
        "current_frequency": int(current_frequency),
        "reachable": reachable,
        "unreachable_sets": round(unreachable, 1),
    }


def estimate_minutes(rows: Iterable[Mapping[str, Any]], config: BudgetConfig) -> float:
    seconds = sum(
        int(row.get("sets") or 0) * (config.set_seconds + int(row.get("rest_s") or 0))
        for row in rows
    )
    return round(seconds / 60.0 + config.warmup_estimate_minutes, 1)


def _delta(changes: list[dict[str, Any]], exercise_id: str, key: str, delta: int) -> None:
    for row in changes:
        if row["exercise_id"] == exercise_id and row["key"] == key:
            row["delta"] += delta
            return
    changes.append({"exercise_id": exercise_id, "key": key, "delta": delta})


def cap_session_sets(
    rows: Sequence[Mapping[str, Any]],
    *,
    effective: Mapping[str, float],
    completed: Mapping[str, float],
    config: BudgetConfig,
    policy: str,
    safety_keys: Iterable[str] = (),
    entities: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Trim a session to the effective weekly budget that is left (MOD-VOL-003).

    Only the reduce and drop policies cap the session; preserve keeps its contract. The cap is
    measured in effective sets, so the remaining budget is the effective weekly target minus the
    effective sets already completed this week and indirect credit counts exactly as the report
    counts it. Items are trimmed accessories first, then compounds, never below the floor, never
    above their template sets and never a set a safety rule removed. The floor is the configured
    main-lift floor for a primary compound, the accessory floor otherwise, and zero
    in drop, where the item is then removed. A group whose own floor is reached keeps its sets:
    the residue is an accepted overshoot, not a second trim.
    """
    out = [dict(row) for row in rows]
    if policy not in {"reduce", "drop"}:
        return {"rows": out, "changed": [], "removed": [], "remaining": {}, "applied": False}
    mapping = config.indirect_by_group if config.set_accounting == "effective" else None
    entities = entities if entities is not None else exercises.taxonomy().entities
    remaining = {
        key: float(effective.get(key, 0.0)) - float(completed.get(key, 0.0))
        for key in config.managed_keys
        if float(effective.get(key, 0.0)) > 0
    }

    def compound(row: Mapping[str, Any]) -> bool:
        entity = entities.get(str(row.get("exercise_id")), {}) or {}
        # primary_compound only: a row/entity main_lift flag is the tracked
        # reference set, not a compound fallback (issue #113 stage 2).
        return bool(entity.get("primary_compound"))

    def floor_for(row: Mapping[str, Any]) -> int:
        if policy == "drop":
            return 0
        if compound(row):
            return config.main_lift_floor
        return config.min_accessory_sets

    def refs_for(row: Mapping[str, Any]) -> tuple[str, ...]:
        item = row.get("item")
        return tuple(getattr(item, "rationale_refs", ()) or row.get("refs") or ())

    changed: list[dict[str, Any]] = []
    ordered = sorted(
        (index for index, row in enumerate(out) if row.get("key") in remaining),
        key=lambda index: (compound(out[index]), -index),
    )
    for index in ordered:
        row = out[index]
        key = str(row["key"])
        if key in safety_keys or SAFETY_REFS & set(refs_for(row)):
            continue
        floor = max(0, floor_for(row))
        while int(row["sets"]) > floor:
            if pattern_sets(out, mapping, ledger_keys=config.ledger_keys).get(key, 0.0) <= max(remaining[key], 0.0):
                break
            row["sets"] = int(row["sets"]) - 1
            _delta(changed, row["exercise_id"], key, -1)
    removed = [row for row in out if int(row["sets"]) <= 0]
    kept = [row for row in out if int(row["sets"]) > 0]
    return {
        "rows": kept,
        "changed": changed,
        "removed": removed,
        "remaining": {key: round(value, 2) for key, value in remaining.items()},
        "applied": True,
    }


def allocate_items(
    rows: Sequence[Mapping[str, Any]],
    *,
    effective: Mapping[str, float],
    completed: Mapping[str, int],
    future_sets: Sequence[Mapping[str, int]],
    persistent: Mapping[str, Mapping[str, Any] | None],
    config: BudgetConfig,
    time_cap_minutes: float,
    safety_keys: Iterable[str] = (),
    allow_top_up: bool = True,
    blocked_volume: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Per-group allocation used by the engine (step 2).

    A group moves only when its own weekly band is crossed and either the total is outside its
    band or the four-week ledger agrees. Accessories only; essential items never move.
    """
    out = [dict(row) for row in rows]
    mapping = config.indirect_by_group if config.set_accounting == "effective" else None
    bands = per_pattern_band(
        effective, config.tolerance, config.band_min,
        managed_keys=config.managed_keys,
    )
    limits = band(effective, config.tolerance)
    projected = projection(
        completed, pattern_sets(out, mapping, ledger_keys=config.ledger_keys),
        future_sets, ledger_keys=config.ledger_keys,
    )
    before_projected = dict(projected)
    before_total = sum(before_projected.values())
    total = before_total
    safety = set(safety_keys)
    changed: list[dict[str, Any]] = []
    blocked: list[str] = []
    blocked_injury: list[dict[str, str]] = []
    actions: dict[str, str] = {}

    def recompute() -> None:
        nonlocal projected, total
        projected = projection(
        completed, pattern_sets(out, mapping, ledger_keys=config.ledger_keys),
        future_sets, ledger_keys=config.ledger_keys,
    )
        total = sum(projected.values())

    total_over = total > limits["high"]
    total_under = total < limits["low"]

    # Only a per-group band breach can produce an action. The total band decides whether to
    # act on it, unless the four-week ledger independently agrees with the same direction.
    for key in config.managed_keys:
        target = float(effective.get(key, 0))
        value = float(projected.get(key, 0))
        band_p = bands[key]
        if value < target - band_p:
            week = "under"
        elif value > target + band_p:
            week = "over"
        else:
            continue
        persistent_status = (persistent.get(key) or {}).get("status")
        agrees = persistent_status == week
        if total_over and week == "over":
            actions[key] = "over"
        elif total_under and week == "under":
            actions[key] = "under"
        elif not total_over and not total_under and agrees:
            actions[key] = week

    # Trim first, then top up, so a total overrun is not made worse.
    for key, direction in list(actions.items()):
        if direction != "over":
            continue
        if not config.trim_enabled:
            blocked.append(f"{key}: over, trim disabled")
            continue
        target = float(effective.get(key, 0))
        high = target + bands[key]
        candidates = [
            index for index, row in enumerate(out)
            if row.get("key") == key and not row.get("essential")
        ]
        for index in reversed(candidates):
            while (
                projected.get(key, 0.0) > high
                and out[index]["sets"] > config.min_accessory_sets
            ):
                out[index]["sets"] -= 1
                _delta(changed, out[index]["exercise_id"], key, -1)
                recompute()
        if projected.get(key, 0.0) > high:
            blocked.append(f"{key}: over, no non-essential set left")

    for key, direction in list(actions.items()):
        if direction != "under":
            continue
        if not allow_top_up or not config.top_up_enabled:
            blocked.append(f"{key}: under, top-up disabled in reduce mode")
            continue
        if key in safety:
            blocked.append(f"{key}: safety cut, not re-added")
            continue
        target = float(effective.get(key, 0))
        low = target - bands[key]
        cap = config.session_cap_pattern.get(key, 0)
        candidates = [
            index for index, row in enumerate(out)
            if row.get("key") == key
            and config.top_up_eligible(row)
            and row["sets"] < config.top_up_cap(row)
        ]
        candidates.sort(key=lambda i: (bool(out[i].get("essential")), i))
        if not candidates:
            blocked.append(f"{key}: under, no non-essential capacity")
            continue
        if blocked_volume and key in blocked_volume:
            # An active region's direct links must not receive added volume (DEC-INJURY-12).
            # A trim above is still allowed; only the top-up is refused.
            blocked_injury.append({"key": key, "region": blocked_volume[key]})
            continue
        # Top up one set at a time and re-project after each, so the pattern cap, the total
        # session cap and the time cap all see the real cumulative effect.
        while projected.get(key, 0.0) < low:
            current = float(sum(row["sets"] for row in out if row.get("key") == key))
            if current >= cap:
                blocked.append(f"{key}: under, session cap reached")
                break
            if sum(row["sets"] for row in out) >= config.session_cap_total:
                blocked.append(f"{key}: under, total session cap reached")
                break
            progressed = False
            for index in candidates:
                if out[index]["sets"] >= config.top_up_cap(out[index]):
                    continue
                out[index]["sets"] += 1
                if estimate_minutes(out, config) > time_cap_minutes:
                    out[index]["sets"] -= 1
                    blocked.append(f"{key}: under, time cap reached")
                    break
                _delta(changed, out[index]["exercise_id"], key, 1)
                recompute()
                progressed = True
                break
            if not progressed:
                break
        if projected.get(key, 0.0) < low and not any(
            item.startswith(f"{key}:") for item in blocked
        ):
            blocked.append(f"{key}: under, no capacity")

    after = pattern_sets(out, mapping, ledger_keys=config.ledger_keys)
    projected_after = projection(
        completed, after, future_sets, ledger_keys=config.ledger_keys
    )
    return {
        "rows": out,
        "actions": actions,
        "changed": changed,
        "blocked": blocked,
        "injury_blocked": blocked_injury,
        "projected_before": before_projected,
        "projected_after": projected_after,
        "total_before": round(before_total, 1),
        "total_after": round(sum(projected_after.values()), 1),
        "target_low": round(limits["low"], 1),
        "target_high": round(limits["high"], 1),
        "time_minutes": estimate_minutes(out, config),
        "top_up": allow_top_up,
    }


def plan_session(
    rows: Sequence[Mapping[str, Any]],
    *,
    completed: Mapping[str, float],
    future_sets: Sequence[Mapping[str, float]],
    effective: Mapping[str, float],
    config: BudgetConfig,
    time_cap_minutes: float,
    policy: str = "preserve",
    entities: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The read-only allocation: trim, top up, cap, or keep today's template.

    The decision is made against the projected week and the effective target, never against
    today's remainder alone. Only non-essential managed rows move; untargeted work is fixed. In
    reduce and drop the preview then applies the same effective weekly cap the engine applies, so
    the page cannot promise more sets than the prescription will carry.
    """
    out = [dict(row) for row in rows]
    mapping = config.indirect_by_group if config.set_accounting == "effective" else None
    before = pattern_sets(
        out, mapping, ledger_keys=config.ledger_keys,
        entities=entities, keys=config.pattern_volume_keys,
    )
    projected = projection(
        completed, before, future_sets, ledger_keys=config.ledger_keys
    )
    projected_before = dict(projected)
    total_before_sets = sum(projected_before.values())
    total_effective = sum(float(value) for value in effective.values())
    limits = band(effective, config.tolerance)
    projected_total = sum(projected.values())
    added: list[dict[str, Any]] = []
    trimmed: list[dict[str, Any]] = []
    action = "keep"
    truncated = False
    time_bound = False

    def recompute() -> None:
        nonlocal projected, projected_total
        projected = projection(
            completed,
            pattern_sets(
                out, mapping, ledger_keys=config.ledger_keys,
                entities=entities, keys=config.pattern_volume_keys,
            ),
            future_sets, ledger_keys=config.ledger_keys,
        )
        projected_total = sum(projected.values())

    if projected_total > limits["high"] and config.trim_enabled:
        action = "trim"
        managed = [
            index for index, row in enumerate(out)
            if row.get("key") in config.managed_keys and not row.get("essential")
        ]
        for index in reversed(managed):
            while (
                projected_total > limits["high"]
                and out[index]["sets"] > config.min_accessory_sets
            ):
                out[index]["sets"] -= 1
                _delta(trimmed, out[index]["exercise_id"], out[index]["key"], -1)
                recompute()
        truncated = projected_total > limits["high"]
    elif projected_total < limits["low"] and config.top_up_enabled:
        action = "top_up"
        while projected_total < limits["low"]:
            candidates = [
                index for index, row in enumerate(out)
                if row.get("key") in config.managed_keys
                and config.top_up_eligible(row)
                and int(row["sets"]) < config.top_up_cap(row)
                and effective.get(row["key"], 0.0) - projected.get(row["key"], 0.0) > 0
            ]
            if not candidates:
                break
            candidates.sort(
                key=lambda index: (
                    bool(out[index].get("essential")),
                    -(effective.get(out[index]["key"], 0.0) - projected.get(out[index]["key"], 0.0)),
                    index,
                )
            )
            progressed = False
            for index in candidates:
                key = out[index]["key"]
                current = pattern_sets(
                    out, mapping, ledger_keys=config.ledger_keys,
                    entities=entities, keys=config.pattern_volume_keys,
                )
                if current[key] >= config.session_cap_pattern.get(key, 0):
                    continue
                if sum(row["sets"] for row in out) >= config.session_cap_total:
                    break
                out[index]["sets"] += 1
                if estimate_minutes(out, config) > time_cap_minutes:
                    out[index]["sets"] -= 1
                    time_bound = True
                    break
                _delta(added, out[index]["exercise_id"], key, 1)
                recompute()
                progressed = True
                break
            if not progressed:
                break

    capped = cap_session_sets(
        out,
        effective=effective,
        completed=completed,
        config=config,
        policy=policy,
        entities=entities,
    )
    out = capped["rows"]
    if capped["changed"] or capped["removed"]:
        action = "cap"
    after = pattern_sets(
        out, mapping, ledger_keys=config.ledger_keys,
        entities=entities, keys=config.pattern_volume_keys,
    )
    projected_after = projection(
        completed, after, future_sets, ledger_keys=config.ledger_keys
    )
    total_after = sum(projected_after.values())
    if not added and not trimmed and not capped["changed"] and not capped["removed"]:
        action = "keep"
    return {
        "action": action,
        "before": before,
        "after": after,
        "added": added,
        "trimmed": trimmed,
        "capped": capped["changed"],
        "removed": [str(row["exercise_id"]) for row in capped["removed"]],
        "remaining": capped["remaining"],
        "policy": policy,
        "projected_before": projected_before,
        "projected_after": projected_after,
        "total_before": round(total_before_sets, 1),
        "total_after": round(total_after, 1),
        "target_low": round(limits["low"], 1),
        "target_high": round(limits["high"], 1),
        "band": round(limits["total"], 1),
        "shortfall_sets": round(max(0.0, total_effective - total_after), 1),
        "unreachable_sets": round(max(0.0, limits["low"] - total_after), 1),
        "time_minutes": estimate_minutes(out, config),
        "time_cap_minutes": float(time_cap_minutes),
        "time_bound": time_bound,
        "truncated": truncated,
    }


def _compensation_similarity(config: BudgetConfig, source: str, receiver: str) -> float:
    if source == receiver:
        return 1.0
    row = config.compensation_similarity.get(source) or {}
    if receiver in row:
        return float(row[receiver])
    reverse = config.compensation_similarity.get(receiver) or {}
    if source in reverse:
        return float(reverse[source])
    return 0.1


def simulate_compensation(
    *,
    session_type: str,
    rows: Sequence[Mapping[str, Any]],
    completed: Mapping[str, float],
    effective: Mapping[str, float],
    projected: Mapping[str, float],
    config: BudgetConfig,
    blocked_volume: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Read-only preview of the 9a compensation slot. Never changes a prescription.

    Freed sets are the non-essential sets of a group that was already filled before today. The
    one optional slot is filled from the best-weighted receiver that is under target and has
    session headroom. Nothing here is applied; `apply` is reserved for 9b.

    `blocked_volume` maps a movement pattern to the active region whose direct links load it.
    A blocked pattern is never a receiver: compensation is an additive step, so it obeys the
    same injury gate as the budget top-up and under-MEV (DEC-INJURY-13). Blocked candidates are
    listed in `injury_blocked` and the next eligible receiver may still be selected.
    """
    if not config.compensation_enabled:
        return {
            "enabled": False,
            "apply": False,
            "status": "disabled",
            "freed": {},
            "source": None,
            "candidates": [],
            "selected": None,
            "note": "9a simulation is disabled in config.",
        }

    # A group is a source only when today's completed work already met its target. Its freed
    # sets are the non-essential sets that could move, never the essential work.
    freed: dict[str, int] = {}
    for key in config.managed_keys:
        target = float(effective.get(key, 0))
        if target <= 0 or float(completed.get(key, 0)) < target:
            continue
        sets = sum(
            int(row.get("sets") or 0)
            for row in rows
            if row.get("key") == key and not row.get("essential")
        )
        if sets > 0:
            freed[key] = sets
    if not freed:
        return {
            "enabled": True,
            "apply": bool(config.compensation_apply),
            "status": "no_filled_accessory",
            "freed": {},
            "source": None,
            "candidates": [],
            "selected": None,
            "note": "No group is filled with a non-essential accessory in this session.",
        }

    source = max(freed, key=lambda key: freed[key])
    freed_total = sum(freed.values())
    today_sets = pattern_sets(rows, ledger_keys=config.ledger_keys)
    session_total = sum(int(row.get("sets") or 0) for row in rows)
    total_high = band(effective, config.tolerance)["high"]
    projected_total = sum(float(value) for value in projected.values())
    weekly_headroom = max(0.0, total_high - projected_total)
    if weekly_headroom <= 0:
        return {
            "enabled": True,
            "apply": bool(config.compensation_apply),
            "status": "weekly_full",
            "freed": freed,
            "source": source,
            "candidates": [],
            "selected": None,
            "note": (
                "The projected week is already at or above the high tolerance band; "
                "9b does not add compensation volume."
            ),
        }
    # A receiver must be under its effective target and have room in the session, the total
    # session cap and the weekly high band. An injury-blocked pattern is skipped, and the next
    # eligible receiver may still win.
    candidates: list[dict[str, Any]] = []
    injury_blocked: list[dict[str, str]] = []
    for slot in config.compensation_slots.get(session_type, ()):
        group = str(slot["group"])
        if group in freed:
            continue
        target = float(effective.get(group, 0))
        shortfall = target - float(projected.get(group, 0))
        if target <= 0 or shortfall <= 0:
            continue
        if blocked_volume and group in blocked_volume:
            # An active region's direct links must not receive added volume (DEC-INJURY-13).
            injury_blocked.append({"key": group, "region": blocked_volume[group]})
            continue
        session_headroom = max(
            0, config.session_cap_pattern.get(group, 0) - today_sets.get(group, 0)
        )
        total_headroom = max(0, config.session_cap_total - session_total)
        # The slot cannot exceed the freed volume, its configured size, the group shortfall,
        # either session cap, or the weekly headroom.
        sets = int(
            min(
                freed_total,
                int(slot["sets"]),
                shortfall,
                session_headroom,
                total_headroom,
                weekly_headroom,
            )
        )
        if sets <= 0:
            continue
        similarity = _compensation_similarity(config, source, group)
        weight = max(config.compensation_floor, 1.0 - similarity)
        candidates.append({
            "group": group,
            "exercise_id": str(slot["exercise_id"]),
            "sets": sets,
            "shortfall": round(shortfall, 1),
            "weight": round(weight, 2),
            "reps_low": int(slot.get("reps_low", 8)),
            "reps_high": int(slot.get("reps_high", 12)),
            "rir_low": int(slot.get("rir_low", 2)),
            "rir_high": int(slot.get("rir_high", 3)),
            "rest_s": int(slot.get("rest_s", 90)),
            "load_source": str(slot.get("load_source", "double_progression")),
        })
    if not candidates:
        return {
            "enabled": True,
            "apply": bool(config.compensation_apply),
            "status": "no_receiver",
            "freed": freed,
            "source": source,
            "candidates": [],
            "injury_blocked": injury_blocked,
            "selected": None,
            "note": (
                "A group is filled, but every receiver is blocked by an active injury."
                if injury_blocked
                else "A group is filled, but no slot receiver is under target with headroom."
            ),
        }

    # Weight is inverse similarity to the source group: the less similar receiver gets the
    # larger share, with the configured floor preventing a zero weight.
    total_weight = sum(float(row["weight"]) for row in candidates)
    for row in candidates:
        row["share"] = round(float(row["weight"]) / total_weight, 2)
    candidates.sort(key=lambda row: (-float(row["weight"]), -int(row["sets"])))
    selected = dict(candidates[0])
    return {
        "enabled": True,
        "apply": bool(config.compensation_apply),
        "status": "simulated",
        "freed": freed,
        "source": source,
        "candidates": candidates,
        "injury_blocked": injury_blocked,
        "selected": selected,
        "note": (
            "Read-only 9a preview; the engine applies this slot only when the budget is on."
            if not config.compensation_apply
            else "Application is enabled: the engine adds the selected slot when the budget is on."
        ),
    }


def drop_mode_active(profile: Mapping[str, Any], cfg: BudgetConfig) -> bool:
    """Whether the 9c drop branch is switched on for this athlete."""
    enabled = (
        bool(profile.get("volume_budget_enabled"))
        if "volume_budget_enabled" in profile else cfg.enabled
    )
    return enabled and cfg.drop_enabled and profile.get("main_lift_policy") == "drop"


def drop_competition_window(
    profile: Mapping[str, Any], on_date: str, window_days: int
) -> dict[str, Any]:
    """Whether a drop needs per-session confirmation on this date.

    This is shared by the engine and the web UI: the checkbox exists only inside this
    window, so the browser must ask Python rather than duplicate the date arithmetic.
    """
    competition = profile.get("competition_date")
    if not competition:
        return {
            "in_window": False,
            "days_until": None,
            "window_days": int(window_days),
            "competition_date": None,
            "reason": "no competition date",
        }
    days = (
        dt.date.fromisoformat(str(competition))
        - dt.date.fromisoformat(str(on_date))
    ).days
    in_window = 0 <= days <= int(window_days)
    return {
        "in_window": in_window,
        "days_until": days,
        "window_days": int(window_days),
        "competition_date": str(competition),
        "reason": (
            f"competition is in {days} days"
            if in_window else "outside competition window"
        ),
    }


def plan_drop_from_store(
    store: StoreView | DocumentView,
    on_date: str,
    session_type: str,
    *,
    config: BudgetConfig | None = None,
    confirmed: bool = False,
    projected_items: Iterable[Mapping[str, Any]] = (),
    projected_sessions: int = 0,
) -> dict[str, Any]:
    """Choose the 9c branch: technique at the high band, else a volume_fill session."""
    cfg = config if config is not None else store.budget
    profile = store.athlete_profile(as_of=on_date) or {}
    if not drop_mode_active(profile, cfg):
        return {"applied": False, "status": "disabled"}

    window = drop_competition_window(profile, on_date, cfg.drop_competition_confirm_days)
    if window["in_window"] and not confirmed:
        return {
            "applied": False,
            "status": "competition_confirmation",
            "note": (
                f"competition is in {window['days_until']} days; drop needs confirmation within "
                f"{window['window_days']} days"
            ),
        }

    template = templates.SessionTemplate.from_document(
        session_type, store.config.session_types,
        collections_document=store.config.collections,
        entities=store.taxonomy.entities if store.taxonomy is not None else None,
        patterns_document=store.config.patterns,
    )
    # A same-date plan is a revision of the recorded session, not a second session. Supply the
    # planned template so report() excludes the date and counts the plan once (DEC-VOLUME-32).
    if not store.sessions(start=on_date, end=on_date).empty:
        projected_items = template_rows(
            session_type,
            templates_body=store.config.session_types,
            entities=store.taxonomy.entities if store.taxonomy is not None else None,
            collections_document=store.config.collections,
            patterns_document=store.config.patterns,
        )
    data = report_from_store(
        store, on_date, config=cfg, session_type=session_type,
        projected_items=projected_items, projected_sessions=projected_sessions,
        with_drop=False,
    )
    effective = data["effective_targets"]
    projected = data["projection"]
    completed = data["completed"]
    total_high = band(effective, cfg.tolerance)["high"]
    projected_total = sum(float(value) for value in projected.values())

    def technique(note: str) -> dict[str, Any]:
        return {
            "applied": True,
            "session_type": "technique",
            "template": templates.SessionTemplate(
                session_type="technique",
                label="Technique (week complete)",
                slots=(),
                schema_version=template.schema_version,
            ),
            "note": note,
        }

    if projected_total >= total_high:
        return technique(
            "projected week is at or above the high tolerance band; technique session"
        )

    filled = {
        key for key in cfg.managed_keys
        if float(effective.get(key, 0)) > 0
        and float(completed.get(key, 0)) >= float(effective.get(key, 0))
    }
    removed = []
    base = []
    for slot in _blueprint_slots(template):
        groups = {pattern_key(slot.default_exercise)} if slot.default_exercise else set()
        if groups & filled:
            removed.append(slot)
        else:
            base.append(slot)
    if not removed:
        return {"applied": False, "status": "no_filled_slot"}

    freed = sum(int(slot.sets) for slot in removed)
    headroom = max(0.0, total_high - (projected_total - freed))
    base_by_group: dict[str, int] = {}
    for slot in base:
        key = pattern_key(slot.default_exercise or "")
        if key:
            base_by_group[key] = base_by_group.get(key, 0) + int(slot.sets)
    headroom = min(
        headroom, max(0.0, cfg.session_cap_total - sum(int(slot.sets) for slot in base))
    )
    if headroom <= 0:
        return technique("removing the filled work leaves no room below the high band")

    source = max(
        filled,
        key=lambda key: sum(
            int(slot.sets) for slot in removed
            if pattern_key(slot.default_exercise or "") == key
        ),
    )
    receivers: list[tuple[float, str]] = []
    for group in cfg.managed_keys:
        if group in filled:
            continue
        shortfall = float(effective.get(group, 0)) - float(projected.get(group, 0))
        if shortfall <= 0:
            continue
        weight = max(
            cfg.compensation_floor,
            1.0 - _compensation_similarity(cfg, source, group),
        )
        receivers.append((weight, group))
    receivers.sort(reverse=True)

    fill_slots = []
    for _weight, group in receivers:
        shortfall = float(effective.get(group, 0)) - float(projected.get(group, 0))
        count = 0
        for candidate in cfg.drop_slots.get(group, ()):
            if count >= cfg.drop_max_slots_per_group or shortfall <= 0 or headroom <= 0:
                break
            group_headroom = max(
                0, cfg.session_cap_pattern.get(group, 0) - base_by_group.get(group, 0)
            )
            sets = int(min(shortfall, int(candidate["sets"]), headroom, group_headroom))
            if sets <= 0:
                continue
            fill_slots.append(templates.Slot(
                id=f"drop:{group}:{candidate['exercise_id']}",
                sets=sets,
                reps_low=int(candidate["reps_low"]),
                reps_high=int(candidate["reps_high"]),
                rir_low=int(candidate["rir_low"]),
                rir_high=int(candidate["rir_high"]),
                rest_s=int(candidate["rest_s"]),
                essential=False,
                load_source=str(candidate["load_source"]),
                default_exercise=str(candidate["exercise_id"]), members=(str(candidate["exercise_id"]),),
            ))
            shortfall -= sets
            headroom -= sets
            count += 1

    if not fill_slots:
        return technique("no under-target receiver has capacity for a fill slot")

    new_type = f"volume_fill_{session_type}"
    return {
        "applied": True,
        "session_type": new_type,
        "template": templates.SessionTemplate(
            session_type=new_type,
            label=f"Volume fill ({session_type} omitted)",
            slots=tuple(base) + tuple(fill_slots),
            schema_version=template.schema_version,
        ),
        "note": {
            "original_session_type": session_type,
            "filled_groups": sorted(filled),
            "freed_sets": freed,
            "high_band": round(total_high, 1),
            "filled_slots": [
                {
                    "exercise_id": slot.default_exercise,
                    "group": pattern_key(slot.default_exercise or ""),
                    "sets": slot.sets,
                }
                for slot in fill_slots
            ],
        },
    }


def _drop_preview(
    store: StoreView | DocumentView,
    on_date: str,
    today_type: str,
    *,
    profile: Mapping[str, Any],
    config: BudgetConfig,
    prior: list[str],
) -> tuple[str, list[dict[str, Any]] | None, dict[str, Any] | None, list[str]]:
    """Preview the engine's competition drop from the current profile flags.

    The report must show what the engine will build, so it runs the same drop decision. A
    missing confirmation (competition window) is reported as held, never silently previewed
    as dropped. Returns the (possibly renamed) type, replacement rows when applied, the note
    and the updated future-type history.
    """
    if str(profile.get("main_lift_policy") or "preserve") != "drop":
        return today_type, None, None, prior
    drop_plan = plan_drop_from_store(store, str(on_date), str(today_type), config=config)
    if drop_plan.get("applied"):
        renamed = str(drop_plan["session_type"])
        return renamed, _rows_for_template(drop_plan["template"]), drop_plan, [renamed]
    if drop_plan.get("status") == "competition_confirmation":
        return today_type, None, drop_plan, prior
    return today_type, None, None, prior


def _future_session_types(
    store: StoreView | DocumentView, on_date: str, count: int, prior: Sequence[str],
    config_stamp: tuple[int, ...] | None = None,
) -> list[str]:
    """List the next session types the schedule would choose after ``prior``.

    `config_stamp` is forwarded to the schedule so the core-boundary path can supply it from
    injected documents rather than the shipped files.
    """
    types: list[str] = []
    history = list(prior)
    for _ in range(count):
        next_type = schedule.next_session_type_from_store(
            store, str(on_date), prior_types=tuple(history), config_stamp=config_stamp,
        )
        types.append(next_type)
        history.append(next_type)
    return types


def report_from_store(
    store: StoreView | DocumentView, on_date: str, *, config: BudgetConfig | None = None,
    session_type: str | None = None,
    projected_items: Iterable[Mapping[str, Any]] = (),
    session_items: Iterable[Mapping[str, Any]] = (),
    projected_sessions: int = 0,
    with_drop: bool = True,
    config_stamp: tuple[int, ...] | None = None,
) -> dict[str, Any]:
    """Read-only weekly budget for a date. Writes nothing.

    `session_items` is the actual shaped session for an open date. It replaces the template
    projection for today's rows; future sessions still use their templates. When `config` is not
    supplied the profile's resolved set accounting and drop flags decide the numbers, so the
    report matches the engine. `with_drop` lets `plan_drop` call in without recursing.
    """
    actual_today_rows = list(session_items)
    cfg = config if config is not None else store.budget
    if config is None:
        accounting = str(
            store.settings_state()["resolved"].get("volume.ledger.set_accounting")
            or cfg.set_accounting
        )
        if accounting != cfg.set_accounting:
            cfg = replace(cfg, set_accounting=accounting)
    start, end = week_bounds(on_date)
    profile = store.athlete_profile(as_of=on_date) or {}
    target_frequency = int(profile.get("sessions_per_week_target") or 3)
    time_cap = float(store.required_target())

    projected_rows = list(projected_items)
    today_sessions = store.sessions(start=str(on_date), end=str(on_date))
    today_done = not today_sessions.empty
    # A plan supplied for a date that already has a session is a revision: the date's work is
    # what the plan replaces, so it is excluded from the completed baseline and the plan is
    # counted once (DEC-VOLUME-30). A read-only report with no plan keeps the old meaning.
    revision = today_done and bool(projected_rows)
    today_type = None
    if today_done:
        today_type = str(today_sessions.iloc[-1].get("session_type") or "unknown")

    mapping = cfg.indirect_by_group if cfg.set_accounting == "effective" else None
    targets = cfg.targets_for(cfg.set_accounting)
    completed = completed_sets_from_store(
        store, on_date=on_date, include_today=today_done and not revision,
        projected=() if revision else projected_rows, mapping=mapping,
        entities=store.taxonomy.entities if store.taxonomy is not None else None,
        keys=cfg.pattern_volume_keys, ledger_keys=cfg.ledger_keys,
    )
    exempt = exemptions_from_store(store, on_date=on_date, ledger_keys=cfg.ledger_keys)
    effective = effective_targets(targets, exempt, ledger_keys=cfg.ledger_keys)
    sessions_done = completed_sessions_from_store(
        store, on_date=on_date,
    ) + int(projected_sessions)

    if revision:
        today_type = session_type or today_type or "unknown"
        today_rows: Sequence[Mapping[str, Any]] = list(projected_rows)
        future_count = max(0, target_frequency - sessions_done)
        prior: list[str] = [today_type]
    elif today_done:
        future_count = max(0, target_frequency - sessions_done)
        today_rows = []
        prior = []
    else:
        future_count = max(0, target_frequency - sessions_done - 1)
        today_type = session_type or schedule.next_session_type_from_store(
            store, str(on_date),
        )
        today_rows = actual_today_rows or template_rows(
            today_type,
            templates_body=store.config.session_types,
            entities=store.taxonomy.entities if store.taxonomy is not None else None,
            collections_document=store.config.collections,
            patterns_document=store.config.patterns,
        )
        prior = [today_type]

    drop_note = None
    if with_drop and not today_done and not revision and today_type:
        today_type, drop_rows, drop_note, prior = _drop_preview(
            store, on_date, str(today_type), profile=profile, config=cfg, prior=prior,
        )
        if drop_rows is not None:
            today_rows = drop_rows
    future_types = _future_session_types(
        store, on_date, future_count, prior, config_stamp=config_stamp,
    )
    future_sets = [
        pattern_sets(
            template_rows(
                session_type,
                templates_body=store.config.session_types,
                entities=store.taxonomy.entities if store.taxonomy is not None else None,
                collections_document=store.config.collections,
                patterns_document=store.config.patterns,
            ),
            mapping, ledger_keys=cfg.ledger_keys,
        )
        for session_type in future_types
    ]

    today_sets = pattern_sets(
        today_rows, mapping, ledger_keys=cfg.ledger_keys,
        entities=store.taxonomy.entities if store.taxonomy is not None else None,
        keys=cfg.pattern_volume_keys,
    )
    policy = str(profile.get("main_lift_policy") or "preserve")
    limits = band(effective, cfg.tolerance)
    plan = None
    if today_rows:
        # The plan is the page's promise about today, so it carries the same cap the engine
        # applies; the week projection below then counts the capped sets, not the template.
        plan = plan_session(
            today_rows,
            completed=completed,
            future_sets=future_sets,
            effective=effective,
            config=cfg,
            time_cap_minutes=time_cap,
            policy=policy,
            entities=(
                store.taxonomy.entities if store.taxonomy is not None else None
            ),
        )
        today_sets = dict(plan["after"])
    projected = projection(
        completed, today_sets, future_sets, ledger_keys=cfg.ledger_keys
    )
    # The four-week ledger is the persistence check: one phase week is not a deficit.
    ledger_start = (dt.date.fromisoformat(str(on_date)) - dt.timedelta(days=28)).isoformat()
    volume_config = volume_feature.VolumeConfig.from_document(
        store.config.volume, store.config.volume_indirect,
        patterns_document=store.config.patterns,
    )
    ledger = volume_feature.compute(
        store.clean_sets(start=ledger_start, end=str(on_date)),
        on_date=str(on_date),
        config=volume_config,
        entities=store.taxonomy.entities if store.taxonomy is not None else None,
    )
    persistent = {
        str(row.get("group")): {
            "status": row["status"],
            "average": row["group_average"],
        }
        for row in ledger["patterns"]
        if str(row.get("group")) in cfg.managed_keys
    }
    per_pattern = per_pattern_status(
        targets=targets,
        effective=effective,
        completed=completed,
        projected=projected,
        rows=today_rows,
        config=cfg,
        persistent=persistent,
        keys=cfg.pattern_volume_keys,
    )
    if today_rows:
        compensation = simulate_compensation(
            session_type=str(today_type),
            rows=today_rows,
            completed=completed,
            effective=effective,
            projected=projected,
            config=cfg,
        )
    else:
        compensation = {
            "enabled": cfg.compensation_enabled,
            "apply": False,
            "status": "today_done" if today_done else "no_session",
            "freed": {},
            "source": None,
            "candidates": [],
            "selected": None,
            "note": "No open session to preview compensation for.",
        }

    return {
        "on_date": str(on_date),
        "week": {"start": start, "end": end},
        "sessions_target": target_frequency,
        "sessions_done": sessions_done,
        "revision": revision,
        "today": {
            "done": today_done,
            "session_type": today_type,
            "sets": today_sets,
        },
        "future": [
            {"session_type": session_type, "sets": sets}
            for session_type, sets in zip(future_types, future_sets, strict=False)
        ],
        "targets": dict(targets),
        "exempt": exempt,
        "effective_targets": effective,
        "completed": completed,
        "projection": projected,
        "per_pattern": per_pattern,
        "main_lift_policy": policy,
        "drop": drop_note,
        "total_target": round(cfg.total_for(cfg.set_accounting), 1),
        "total_effective": round(sum(effective.values()), 1),
        "total_projected": round(sum(projected.values()), 1),
        "band": {
            "total": round(limits["total"], 1),
            "low": round(limits["low"], 1),
            "high": round(limits["high"], 1),
        },
        "session_cap": {
            "total": cfg.session_cap_total,
            "per_pattern": dict(cfg.session_cap_pattern),
        },
        "parameters": {
            "weekly_total": round(cfg.total_target(), 1),
            "tolerance": cfg.tolerance,
            "band_min": cfg.band_min,
            "trim_enabled": cfg.trim_enabled,
            "top_up_enabled": cfg.top_up_enabled,
            "min_accessory_sets": cfg.min_accessory_sets,
            "top_up_max_sets_per_item_accessory": cfg.top_up_max_sets_per_item_accessory,
            "top_up_max_sets_per_item_main": cfg.top_up_max_sets_per_item_main,
            "set_seconds": cfg.set_seconds,
            "warmup_estimate_minutes": cfg.warmup_estimate_minutes,
            "session_time_target_minutes": time_cap,
            "main_lift_floor": cfg.main_lift_floor,
            "session_cap_total": cfg.session_cap_total,
            "session_cap_per_pattern": dict(cfg.session_cap_pattern),
        },
        "feasibility": feasibility(
            effective, cfg, current_frequency=target_frequency
        ),
        "compensation": compensation,
        "plan": plan,
        "note": (
            "Read-only projection. When actual session items are supplied they replace the "
            "template projection for today; the live prescription may still include "
            "history-driven sets (for example under-MEV). Per-group status and capacity are "
            "read-only; the engine applies the budget only when the profile flag is on."
        ),
    }





def headroom_from_store(store: StoreView | DocumentView, on_date: str) -> dict[str, Any]:
    """Per-pattern headroom and sessions remaining, in the one shape the advice layer reads.

    Shared by the web route and the intelligence capability so the Longevity prose can state these
    numbers without recomputing them (DEC-LONGEVITY-05). Read-only.
    """
    budget = report_from_store(store, on_date)
    per_pattern = budget.get("per_pattern") or {}
    profile = store.athlete_profile(as_of=on_date) or {}
    target = int(profile.get("sessions_per_week_target") or 0)
    sessions_remaining = (
        max(0, target - completed_sessions_from_store(store, on_date=on_date))
        if target else None
    )
    return {
        "per_pattern": {
            key: {
                "status": row.get("status"),
                "short": row.get("short"),
                "headroom_sets": (row.get("top_up_capacity") or {}).get("sets", 0),
            }
            for key, row in per_pattern.items()
        },
        "sessions_remaining": sessions_remaining,
    }


def week_panel_from_store(
    store: StoreView | DocumentView,
    on_date: str,
    items,
    *,
    config: BudgetConfig | None = None,
    session_type: str | None = None,
    projected_items: Iterable[Mapping[str, Any]] = (),
    projected_sessions: int = 0,
) -> dict[str, Any]:
    """Weekly position after this session, using the same report as the engine."""
    cfg = config if config is not None else store.budget
    rows = [
        {
            "exercise_id": str(item["exercise_id"] if isinstance(item, Mapping)
                              else item.exercise_id),
            "sets": int(item["sets"] if isinstance(item, Mapping) else item.sets),
        }
        for item in items
    ]
    # Derived types have no template; the panel has the actual shaped items instead.
    report_type = (
        session_type
        if session_type in templates.SESSION_TYPES or session_type == "accessory"
        else None
    )
    data = report_from_store(
        store, on_date, config=cfg, session_type=report_type,
        projected_items=projected_items, session_items=rows,
        projected_sessions=projected_sessions,
        with_drop=False,
    )
    mapping = cfg.indirect_by_group if cfg.set_accounting == "effective" else None
    today_sets = pattern_sets(
        rows, mapping, ledger_keys=cfg.ledger_keys,
        entities=store.taxonomy.entities if store.taxonomy is not None else None,
        keys=cfg.pattern_volume_keys,
    )
    after = projection(
        data["completed"], today_sets, (), ledger_keys=cfg.ledger_keys
    )
    groups = {}
    for key in cfg.managed_keys:
        target = float(data["effective_targets"].get(key, 0))
        groups[key] = {
            "target": round(target, 1),
            "completed": int(data["completed"].get(key, 0)),
            "after": round(after.get(key, 0), 1),
            "remaining": round(max(0.0, target - after.get(key, 0)), 1),
        }
    sessions_done = int(data["sessions_done"])
    sessions_target = int(data["sessions_target"])
    today_slot = 0 if data.get("revision") else 1
    return {
        "on_date": str(on_date),
        "week": data["week"],
        "sessions_target": sessions_target,
        "sessions_done": sessions_done,
        "sessions_remaining": max(0, sessions_target - sessions_done - today_slot),
        "target": round(data["total_effective"], 1),
        "completed": round(sum(data["completed"].values()), 1),
        "after": round(sum(after.values()), 1),
        "remaining": round(max(0.0, data["total_effective"] - sum(after.values())), 1),
        "band": data["band"],
        "high_band_reached": sum(after.values()) >= data["band"]["high"],
        "groups": groups,
        "feasibility": data["feasibility"],
        "session_type": session_type,
    }


def _budget_rows(
    context, items, keys: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Shape prescription items into the rows the allocator and report consume.

    Each row keeps its original index so a removed or resized row can be mapped back to the
    caller's item, and resolves the movement-pattern key used by the volume ledger. `keys`
    is the gathered pattern -> volume-key mapping; without it the lookup falls back to the
    shipped registry.
    """
    rows: list[dict[str, Any]] = []
    for index, item in enumerate(items):
        entity = context.entity(item.exercise_id) or {}
        pattern = entity.get("pattern")
        key = (
            volume_feature.volume_target_key(str(pattern), keys=keys)
            if pattern else None
        )
        rows.append({
            "index": index,
            "item": item,
            "exercise_id": item.exercise_id,
            "sets": int(item.sets),
            "essential": bool(item.essential),
            "main_lift": bool(entity.get("main_lift")),
            "rest_s": int(item.rest_s or 0),
            "key": key,
        })
    return rows


def _apply_budget_rows(items, capped) -> list[Any]:
    """Rebuild the item tuple from the capped rows, dropping removed items.

    A resized item cites MOD-VOL-003 so the change is visible in its rationale. An untouched
    item is returned as the same object, preserving identity for later stages.
    """
    removed = {row.get("index") for row in capped["removed"]}
    by_index = {
        row["index"]: row
        for row in capped["rows"]
        if int(row["sets"]) != int(row["item"].sets)
    }
    out: list[Any] = []
    for index, item in enumerate(items):
        if index in removed:
            continue
        row = by_index.get(index)
        if row is None:
            out.append(item)
            continue
        refs = item.rationale_refs
        if "MOD-VOL-003" not in refs:
            refs = refs + ("MOD-VOL-003",)
        out.append(replace(item, sets=int(row["sets"]), rationale_refs=refs))
    return out


def _budget_warnings(result, capped) -> list[str]:
    """Describe every set change, weekly-cap action and injury volume block.

    A blocked action is only warned when something changed or the week already sits outside
    its band, so a blocked no-op does not add noise to the session.
    """
    warnings: list[str] = []
    if capped["changed"]:
        changes = ", ".join(
            f"{row['exercise_id']}{row['delta']:+d}" for row in capped["changed"]
        )
        warnings.append(f"MOD-VOL-003: weekly cap; {changes}")
    if capped["removed"]:
        names = ", ".join(str(row["exercise_id"]) for row in capped["removed"])
        warnings.append(f"MOD-VOL-003: weekly cap removed {names}")
    if result["changed"]:
        changes = ", ".join(
            f"{row['exercise_id']}{row['delta']:+d}" for row in result["changed"]
        )
        warnings.append(f"MOD-VOL-003: volume budget; {changes}")
    outside = (
        result["total_before"] < result["target_low"]
        or result["total_before"] > result["target_high"]
    )
    if result["blocked"] and (result["changed"] or outside):
        warnings.append("MOD-VOL-003: " + "; ".join(result["blocked"]))
    if result.get("injury_blocked"):
        warnings.append(
            "MOD-INJURY-001: no added volume on "
            + ", ".join(
                f"{row['key']} ({row['region'].replace('_', ' ')})"
                for row in result["injury_blocked"]
            )
        )
    return warnings


def apply_from_store(
    items,
    *,
    store: StoreView | DocumentView,
    context,
    for_date: str,
    session_type: str,
    config: BudgetConfig | None = None,
    projected_items: Iterable[Mapping[str, Any]] = (),
    projected_sessions: int = 0,
    blocked_volume: Mapping[str, str] | None = None,
) -> tuple[tuple, tuple[str, ...], dict[str, Any]]:
    """Apply the per-group budget to a session's items. No-op unless the profile enables it.

    `blocked_volume` maps a movement pattern to the active region whose direct links load it.
    Such a pattern may still be trimmed (reduce/drop) but is never topped up (DEC-INJURY-12).
    """
    cfg = config if config is not None else store.budget
    profile = store.athlete_profile(as_of=for_date) or {}
    if "volume_budget_enabled" in profile:
        enabled = bool(profile.get("volume_budget_enabled"))
    else:
        enabled = cfg.enabled
    if not enabled:
        return tuple(items), (), {"enabled": False}

    rows = _budget_rows(context, items, keys=cfg.pattern_volume_keys)
    same_date = not store.sessions(start=for_date, end=for_date).empty
    data = report_from_store(
        store, for_date, config=cfg, session_type=session_type,
        projected_items=rows if same_date else projected_items,
        session_items=rows,
        projected_sessions=projected_sessions,
        with_drop=False,
    )
    policy = str(profile.get("main_lift_policy") or "preserve")
    safety = {
        row["key"] for row in rows
        if row["key"] and SAFETY_REFS & set(row["item"].rationale_refs)
    }
    persistent = {
        key: diag.get("persistent") for key, diag in data["per_pattern"].items()
    }
    time_cap = float(store.required_target())
    result = allocate_items(
        rows,
        effective=data["effective_targets"],
        completed=data["completed"],
        future_sets=[entry["sets"] for entry in data["future"]],
        persistent=persistent,
        config=cfg,
        time_cap_minutes=time_cap,
        safety_keys=safety,
        allow_top_up=policy != "reduce",
        blocked_volume=blocked_volume,
    )
    capped = cap_session_sets(
        result["rows"],
        effective=data["effective_targets"],
        completed=data["completed"],
        config=cfg,
        policy=policy,
        safety_keys=safety,
        entities=store.taxonomy.entities if store.taxonomy is not None else None,
    )
    out = _apply_budget_rows(items, capped)
    warnings = _budget_warnings(result, capped)
    note = {
        "enabled": True,
        "main_lift_policy": policy,
        "main_lift_floor": cfg.main_lift_floor,
        "actions": result["actions"],
        "changed": result["changed"] + capped["changed"],
        "weekly_cap": {
            "policy": policy,
            "remaining": capped["remaining"],
            "changed": capped["changed"],
            "removed": [str(row["exercise_id"]) for row in capped["removed"]],
            "main_lift_floor": cfg.main_lift_floor,
        },
        "blocked": result["blocked"],
        "injury_blocked": result.get("injury_blocked", []),
        "top_up": result.get("top_up", True),
        "total_before": result["total_before"],
        "total_after": result["total_after"],
        "time_minutes": result["time_minutes"],
    }
    return tuple(out), tuple(warnings), note


def record_exemptions(
    conn,
    *,
    prescription_id: str,
    effective_on: str,
    session_type: str,
    items,
) -> None:
    """Record sets a safety rule removed so the budget never re-adds them (DEC-VOLUME-06).

    Called after the prescription is stored. Items removed entirely are not recorded: the
    budget only tops up items that are present, so it cannot resurrect them.
    """
    snapshot = generated_snapshot.snapshot_for_prescription(conn, prescription_id)
    snapshot_slots = generated_snapshot.slots_by_exercise(snapshot)
    original_sets: dict[str, int] = {}
    if snapshot_slots:
        original_sets = {
            exercise: int(spec.get("sets") or 0)
            for exercise, spec in snapshot_slots.items()
        }
    else:
        try:
            template = templates.SessionTemplate.load(session_type)
        except (ValueError, KeyError):
            return
        for slot in template.slots:
            exercises = list(slot.members)
            for exercise in exercises:
                original_sets[str(exercise)] = int(slot.sets)
    for item in items:
        is_mapping = isinstance(item, Mapping)
        exercise = str(item["exercise_id"] if is_mapping else item.exercise_id)
        original = original_sets.get(exercise)
        if original is None:
            continue
        refs = (
            item.get("rationale_refs") or item.get("refs") or ()
            if is_mapping else item.rationale_refs
        )
        sets = int(item["sets"] if is_mapping else item.sets)
        safety = SAFETY_REFS & set(refs)
        if not safety or sets >= original:
            continue
        key = pattern_key(exercise)
        if key is None:
            continue
        repositories.append_volume_exemption(
            conn,
            prescription_id=prescription_id,
            effective_on=effective_on,
            pattern=key,
            sets=original - sets,
            source=sorted(safety)[0],
        )

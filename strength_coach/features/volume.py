"""Weekly hard-set ledger by movement pattern.

This is a report, not a prescription controller. It answers "how much did each pattern get?"
and compares the average to a broad config range, so volume drift is visible without inventing
automatic set caps. The readiness set valve was removed on 2026-12-06 (DEC-READINESS-25);
no poor-readiness set cut exists.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pandas as pd

from strength_coach.utils import config_io, exercises, pattern_registry


def derive_ledger_keys(
    raw: Mapping[str, Any] | None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Derive the ordered ledger and managed groups from the required YAML maps.

    Structural policy (issue #98 PR 4): `budget.weekly_target` is the ordered
    ledger group source, and `landmarks` names the managed subset. Both
    sections are required; every landmark group must be a target key. There is
    no compiled list and no code default. The managed order follows the
    weekly-target order, matching the old `MANAGED_KEYS` order.
    """
    document = raw or {}
    budget = document.get("budget")
    if not isinstance(budget, Mapping):
        raise ValueError("volume config missing required key: budget")
    targets = budget.get("weekly_target")
    if not isinstance(targets, Mapping) or not targets:
        raise ValueError("volume config missing required key: budget.weekly_target")
    keys = tuple(str(key) for key in targets)
    if any(not key for key in keys):
        raise ValueError("volume config budget.weekly_target must not contain empty keys")
    if len(set(keys)) != len(keys):
        raise ValueError(
            "volume config budget.weekly_target must not contain duplicate keys"
        )
    landmarks = document.get("landmarks")
    if not isinstance(landmarks, Mapping) or not landmarks:
        raise ValueError("volume config missing required key: landmarks")
    landmark_keys = tuple(str(group) for group in landmarks)
    if any(not group for group in landmark_keys):
        raise ValueError("volume config landmarks must not contain empty groups")
    if len(set(landmark_keys)) != len(landmark_keys):
        raise ValueError("volume config landmarks must not contain duplicate groups")
    unknown = [group for group in landmark_keys if group not in keys]
    if unknown:
        raise ValueError(
            "volume config landmarks must be ledger keys in "
            f"budget.weekly_target: {unknown}"
        )
    landmark_set = set(landmark_keys)
    managed = tuple(key for key in keys if key in landmark_set)
    return keys, managed


@dataclass(frozen=True)
class VolumeConfig:
    """Target and accounting settings used to summarize training volume."""

    window_weeks: int = 4
    ledger_coverage: str = "unknown"
    set_accounting: str = "hard"
    indirect_by_group: Mapping[str, Mapping[str, float]] | None = None
    targets: dict[str, tuple[float, float]] | None = None
    #: YAML `landmarks`/`apply_mrv_cap` (issue #96 PR B): required,
    #: no code default; missing keys fail fast on both paths.
    landmarks: dict[str, tuple[float, float, float, float]] = field(kw_only=True)
    apply_mrv_cap: bool = field(kw_only=True)
    #: Ordered ledger and managed groups derived from the required YAML
    #: `budget.weekly_target` and `landmarks` (issue #98 PR 4); no code default.
    ledger_keys: tuple[str, ...] = field(kw_only=True)
    managed_keys: tuple[str, ...] = field(kw_only=True)
    under_mev_enabled: bool = True
    under_mev_weeks: int = 3
    under_mev_add_sets: int = 1
    #: Shared main-lift permission (`top_up`), used by under-MEV and the budget stage.
    top_up_allow_main: bool = False
    #: Pattern -> volume target key mapping from the pattern registry
    #: document (`config/patterns.v1.yaml`, issue #113 stage 2). Carried
    #: on the config so document builds use the gathered mapping and
    #: never re-read the config directory; empty only for directly
    #: constructed test configs, which fall back to the shipped registry.
    # compare=False: derived from the patterns document, which is
    # snapshotted separately; equality is about the volume policy.
    pattern_volume_keys: Mapping[str, str] = field(
        default_factory=dict, compare=False, repr=False
    )
    source_path: Path = Path()

    @classmethod
    def from_document(
        cls,
        raw: Mapping[str, Any] | None,
        indirect_raw: Mapping[str, Any] | None = None,
        *,
        source: Path | None = None,
        patterns_document: Mapping[str, Any] | None = None,
    ) -> VolumeConfig:
        """Build from already-parsed volume and indirect-volume documents.

        The core-boundary path uses this: both documents are part of the input, so the engine
        never reads a file. `load` delegates here so the two paths cannot validate differently.
        """
        raw = raw or {}
        for key in ("apply_mrv_cap", "landmarks"):
            if key not in raw or raw[key] is None:
                raise ValueError(f"volume config missing required key: {key}")
        targets = {
            str(key): (float(value[0]), float(value[1]))
            for key, value in (raw.get("targets") or {}).items()
        }
        under = raw.get("under_mev") or {}
        top_up = raw.get("top_up") or {}
        if "allow_main_top_up" not in top_up or top_up["allow_main_top_up"] is None:
            raise ValueError("volume config missing required key: top_up.allow_main_top_up")
        landmarks = {}
        for key, value in (raw.get("landmarks") or {}).items():
            for landmark_key in ("mev", "mav", "mrv"):
                if landmark_key not in value or value[landmark_key] is None:
                    raise ValueError(
                        f"volume config missing required key: "
                        f"landmarks.{key}.{landmark_key}"
                    )
            mav = value["mav"]
            if len(mav) != 2:
                raise ValueError(
                    f"volume config landmarks.{key}.mav must be a pair"
                )
            landmarks[str(key)] = (
                float(value["mev"]),
                float(mav[0]),
                float(mav[1]),
                float(value["mrv"]),
            )
        ledger_keys, managed_keys = derive_ledger_keys(raw)
        coverage = str((raw.get("ledger") or {}).get("coverage", "unknown"))
        if coverage not in ("unknown", "complete"):
            raise ValueError("volume ledger coverage must be unknown or complete")
        accounting = str((raw.get("ledger") or {}).get("set_accounting", "hard"))
        if accounting not in ("hard", "effective"):
            raise ValueError("volume ledger set_accounting must be hard or effective")
        indirect = {
            str(group): {str(target): float(weight) for target, weight in (targets or {}).items()}
            for group, targets in ((indirect_raw or {}).get("by_group") or {}).items()
        }
        return cls(
            window_weeks=int(raw.get("window_weeks", 4)),
            ledger_coverage=coverage,
            set_accounting=accounting,
            indirect_by_group=indirect,
            targets=targets,
            landmarks=landmarks,
            apply_mrv_cap=bool(raw["apply_mrv_cap"]),
            ledger_keys=ledger_keys,
            managed_keys=managed_keys,
            under_mev_enabled=bool(under.get("enabled", True)),
            under_mev_weeks=max(1, int(under.get("weeks", 3))),
            under_mev_add_sets=max(1, int(under.get("add_sets", 1))),
            top_up_allow_main=bool(top_up["allow_main_top_up"]),
            pattern_volume_keys=(
                pattern_registry.volume_keys_from_document(patterns_document)
                if patterns_document is not None
                else {}
            ),
            source_path=source or Path(),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> VolumeConfig:
        raw, source = config_io.load_yaml("volume", path)
        indirect_raw, _indirect_source = config_io.load_optional_yaml("volume_indirect")
        patterns_raw, _patterns_source = config_io.load_optional_yaml("patterns")
        return cls.from_document(
            raw, indirect_raw, source=source,
            patterns_document=patterns_raw or None,
        )

    def landmark(self, pattern: str) -> tuple[float, float, float, float] | None:
        if self.landmarks:
            return self.landmarks.get(str(pattern))
        if self.targets and str(pattern) in self.targets:
            low, high = self.targets[str(pattern)]
            return (low, low, high, high)
        return None


@dataclass(frozen=True)
class PatternVolume:
    """Volume totals and set counts for one movement pattern."""

    pattern: str
    weeks: tuple[int, ...]
    total: int
    average: float
    target: tuple[float, float] | None
    status: str
    mev: float | None = None
    mav: tuple[float, float] | None = None
    mrv: float | None = None
    # The landmark key this pattern is judged under. Several raw patterns can share one
    # (core_anti_extension and core_flexion both count as "core"), so the status belongs to
    # the group, not to the row: a sub-pattern below MEV must not add volume to its sibling.
    group: str = ""
    group_average: float = 0.0
    effective_total: float = 0.0

    def as_dict(self) -> dict:
        return {
            "pattern": self.pattern,
            "group": self.group or self.pattern,
            "weeks": list(self.weeks),
            "total": self.total,
            "average": round(self.average, 2),
            "group_average": round(self.group_average, 2),
            "effective_total": round(self.effective_total, 2),
            "raw_total": self.total,
            "raw_average": round(self.average, 2),
            "indirect_total": round(max(0.0, self.effective_total - self.total), 2),
            "effective_average": round(self.group_average, 2),
            "target": list(self.target) if self.target else None,
            "status": self.status,
            "mev": self.mev,
            "mav": list(self.mav) if self.mav else None,
            "mrv": self.mrv,
        }


_SHIPPED_REGISTRY_CACHE: dict[str, Any] = {}


def _shipped_registry() -> pattern_registry.PatternRegistry:
    """The shipped pattern registry, cached on the config file stamps.

    Adapter-path convenience only: document builds pass their gathered
    registry/mapping explicitly and never reach this read.
    """
    stamp = config_io.source_stamp(("patterns", "taxonomy"))
    cached = _SHIPPED_REGISTRY_CACHE.get("entry")
    if cached is not None and cached[0] == stamp:
        return cached[1]
    registry = pattern_registry.PatternRegistry.load()
    _SHIPPED_REGISTRY_CACHE["entry"] = (stamp, registry)
    return registry


def volume_target_key(
    pattern: str,
    *,
    registry: pattern_registry.PatternRegistry | None = None,
    keys: Mapping[str, str] | None = None,
    unregistered: str = "raise",
) -> str:
    """Map a taxonomy pattern to its configured volume target key.

    The mapping is owned by the configuration/collection layer
    (`volume_key` per pattern in `config/patterns.v1.yaml`, issue #113
    stage 2), never by code: this function only looks it up. Callers on
    a document build pass the gathered `registry` or `keys` mapping so
    replay reads no config file; adapter callers may omit both and read
    the shipped registry. An unregistered pattern fails fast rather
    than silently landing in an identity ledger group. The empty and
    ``unknown`` sentinels pass through unchanged: they name the absence
    of a pattern, not a mapping decision.

    `unregistered="raw"` is for required-pattern requirements only: a
    requirement naming an unregistered pattern is unsatisfiable, and
    keeping its raw name as the coverage key preserves that verdict
    instead of crashing the build. Ledger/grouping callers keep the
    fail-fast default.
    """
    raw = str(pattern)
    if raw in ("", "unknown"):
        return raw
    if keys:
        try:
            return str(keys[raw])
        except KeyError:
            if unregistered == "raw":
                return raw
            raise pattern_registry.PatternRegistryError(
                f"patterns: no volume_key mapping for unregistered pattern {raw!r}"
            ) from None
    try:
        return (registry or _shipped_registry()).volume_key(raw)
    except pattern_registry.PatternRegistryError:
        if unregistered == "raw":
            return raw
        raise


def compute(
    sets: pd.DataFrame, *, on_date: str | None = None,
    config: VolumeConfig | None = None,
    excluded_weeks: Iterable[int] = (),
    reset_weeks: Iterable[int] = (),
    entities: Mapping[str, Mapping[str, Any]] | None = None,
    judge_landmarks: bool = True,
) -> dict:
    """Compute rolling calendar-window volume for each landmark group.

    The window is the current ISO week plus the configured preceding weeks. Weeks may be
    excluded or reset; a reset week breaks the evidence chain and is not counted as a training
    week. Patterns are judged as a *landmark group*, not individually, and effective accounting
    adds indirect sets to the receiving group. The returned coverage block states the
    denominator and which weeks were observed, so a sparse ledger is visible rather than read
    as zero training.
    """
    cfg = config if config is not None else VolumeConfig.load()
    if sets.empty or "date" not in sets or "exercise_id" not in sets:
        return {"from": on_date, "to": on_date, "weeks": [], "patterns": [],
                "source_sessions": []}
    frame = sets.copy()
    frame["date"] = pd.to_datetime(frame["date"])
    end = pd.Timestamp(on_date) if on_date else frame["date"].max()
    # Calendar-window denominator: the current (possibly partial) ISO week counts as a full
    # week under complete coverage; otherwise the old observed-week denominator is kept.
    current_week_start = end.normalize() - pd.Timedelta(days=end.weekday())
    start = current_week_start - pd.Timedelta(weeks=cfg.window_weeks - 1)
    calendar_labels = [
        int((current_week_start - pd.Timedelta(weeks=offset)).isocalendar().week)
        for offset in range(cfg.window_weeks - 1, -1, -1)
    ]
    if "is_working_set" in frame:
        frame = frame[frame["is_working_set"].astype(bool)]
    frame = frame[(frame["date"] >= start) & (frame["date"] <= end)]
    if frame.empty:
        return {"from": start.date().isoformat(), "to": end.date().isoformat(),
                "weeks": [], "patterns": [], "source_sessions": []}

    taxonomy = entities if entities is not None else exercises.taxonomy().entities
    frame["pattern"] = frame["exercise_id"].map(
        lambda value: (taxonomy.get(str(value), {}) or {}).get("pattern")
    )
    frame = frame[frame["pattern"].notna()]
    frame["iso_week"] = frame["date"].dt.isocalendar().week.astype(int)
    observed = sorted(frame["iso_week"].unique().tolist())
    excluded = {int(week) for week in excluded_weeks}
    resets = {int(week) for week in reset_weeks}
    labels = [week for week in calendar_labels if week not in excluded]
    # Unknown coverage cannot claim an unobserved week as zero; only observed weeks count.
    if cfg.ledger_coverage == "unknown":
        labels = [week for week in observed if week not in excluded]
    training_weeks = len((set(observed) - resets) & set(labels))
    # A reset (zero/missed/break) week deliberately does not count as training evidence.
    denominator = max(1, len(labels))
    # Two passes: collect the raw patterns, then judge each *landmark group* as a whole.
    # Judging a raw pattern against a merged landmark is what made a low hanging_leg_raise
    # add a set to a well-trained ab_wheel (DEC-VOLUME-05).
    week_positions = {week: index for index, week in enumerate(labels)}
    indirect: dict[str, list[float]] = {}
    if cfg.set_accounting == "effective":
        for row in frame.itertuples(index=False):
            direct = volume_target_key(str(row.pattern), keys=cfg.pattern_volume_keys)
            for target, weight in (cfg.indirect_by_group or {}).get(direct, {}).items():
                if target == direct or target not in (cfg.landmarks or {}):
                    continue
                indirect.setdefault(target, [0.0] * len(labels))[
                    week_positions[int(cast(Any, row.iso_week))]
                ] += float(weight)
    grouped: dict[str, list[dict]] = {}
    for pattern, group in frame.groupby("pattern"):
        counts = [int((group["iso_week"] == week).sum()) for week in labels]
        total = sum(counts)
        grouped.setdefault(volume_target_key(str(pattern), keys=cfg.pattern_volume_keys), []).append({
            "pattern": str(pattern),
            "counts": tuple(counts),
            "total": total,
            "average": total / denominator,
        })

    for target_key, _counts in indirect.items():
        if target_key not in grouped:
            grouped[target_key] = [{
                "pattern": f"indirect:{target_key}",
                "counts": tuple(0 for _ in labels),
                "total": 0,
                "average": 0.0,
            }]
    rows: list[PatternVolume] = []
    for target_key, members in grouped.items():
        landmark = cfg.landmark(target_key) if target_key else None
        target = (landmark[0], landmark[3]) if landmark else None
        indirect_total = sum(indirect.get(target_key, [0.0] * len(labels)))
        group_average = (
            sum(member["total"] for member in members) + indirect_total
        ) / denominator
        if not judge_landmarks:
            # Flag-on consumers overlay the core's authoritative judgement;
            # keep this reducer descriptive and do not compute a shadow status.
            status = "not_judged"
        elif landmark is None:
            status = "untargeted"
        elif training_weeks < len(labels):
            # A zero/missed/break week resets the under-MEV clock; do not add sets on stale evidence.
            status = "insufficient_training"
        elif group_average < landmark[0]:
            status = "under"
        elif group_average > landmark[3]:
            status = "over"
        elif group_average > landmark[2]:
            status = "high"
        else:
            status = "within"
        for member in members:
            rows.append(PatternVolume(
                member["pattern"], member["counts"], member["total"], member["average"],
                target, status,
                mev=landmark[0] if landmark else None,
                mav=(landmark[1], landmark[2]) if landmark else None,
                mrv=landmark[3] if landmark else None,
                group=target_key,
                group_average=group_average,
                effective_total=float(sum(member["total"] for member in members) + indirect_total),
            ))
    rows.sort(key=lambda row: (-row.total, row.pattern))
    groups = []
    for target_key, members in sorted(grouped.items()):
        counts = [
            sum(float(member["counts"][index]) for member in members)
            for index in range(len(labels))
        ]
        indirect_counts = list(indirect.get(target_key, [0.0] * len(labels)))
        effective_counts = [
            round(counts[index] + indirect_counts[index], 2)
            for index in range(len(labels))
        ]
        total = sum(counts)
        effective_total = sum(effective_counts)
        groups.append({
            "group": target_key,
            "counts": counts,
            "indirect_counts": [round(value, 2) for value in indirect_counts],
            "effective_counts": effective_counts,
            "total": total,
            "effective_total": round(effective_total, 2),
            "average": round(total / denominator, 2),
            "effective_average": round(effective_total / denominator, 2),
        })
    # Report zero weeks explicitly; the caller must see a sparse ledger, not infer it.
    zero_weeks = [week for week in labels if week not in set(observed)]
    return {
        "from": start.date().isoformat(),
        "to": end.date().isoformat(),
        "weeks": labels,
        "patterns": [row.as_dict() for row in rows],
        "groups": groups,
        "source_sessions": (
            sorted({str(value) for value in frame["session_id"]})
            if "session_id" in frame
            else []
        ),
        "coverage": {
            "mode": cfg.ledger_coverage,
            "accounting": cfg.set_accounting,
            "window_weeks": cfg.window_weeks,
            "denominator": len(labels),
            "observed_weeks": len(set(observed) & set(labels)),
            "zero_weeks": zero_weeks,
            "excluded_weeks": sorted(excluded),
            "reset_weeks": sorted(resets),
            "training_weeks": training_weeks,
            "complete": training_weeks == len(labels),
        },
    }


def reset_weeks(
    breaks: Iterable[Mapping[str, Any]], for_date: str, weeks: int
) -> tuple[int, ...]:
    """ISO weeks to reset the under-MEV clock: declared breaks/deloads in the window.

    Shared by the Python reducer and the Rust exporter (issue #96) so
    both paths judge the same evidence chain.
    """
    end = cast(pd.Timestamp, pd.Timestamp(for_date))
    current = cast(pd.Timestamp, end.normalize()) - pd.Timedelta(days=end.weekday())
    start = current - pd.Timedelta(weeks=max(1, weeks) - 1)

    cancelled = {
        int(row["cancels_break_id"]) for row in breaks
        if row.get("cancels_break_id") is not None
    }
    out: set[int] = set()
    for row in breaks:
        if row.get("cancels_break_id") is not None:
            continue
        if int(row["break_id"]) in cancelled:
            continue
        begins = cast(
            pd.Timestamp,
            max(start, cast(pd.Timestamp, pd.Timestamp(str(row["starts_on"])))),
        )
        finish = min(end, cast(pd.Timestamp, pd.Timestamp(str(row["ends_on"]))))
        if finish < begins:
            continue
        cursor = cast(
            pd.Timestamp, begins.normalize() - pd.Timedelta(days=begins.weekday())
        )
        while cursor <= finish:
            out.add(int(cursor.isocalendar()[1]))
            cursor = cast(pd.Timestamp, cursor + pd.Timedelta(days=7))
    return tuple(sorted(out))

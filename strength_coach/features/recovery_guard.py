"""Advisory recovery guard derived from qualifying sets on primary compounds.

There is no exposure ledger: a qualifying set is a clean working set on a primary compound
whose RIR and rep range match the guard config and that has a valid e1RM. A qualifying set
therefore also produces a valid e1RM observation; a set with no usable load does not count.
The guard only reports that another near-maximal exposure should wait; it never changes a load,
set or RIR. It evaluates whole dates: the lookback and recovery windows are inclusive
calendar-day counts, not elapsed hours. Sets outside the configured range are ordinary hard
training and are left to the existing readiness, volume and fatigue rules.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from strength_coach.features import derived
from strength_coach.store import queries
from strength_coach.utils import config_io, exercises

WINDOW_KEYS = ("upper", "unknown", "lower_2rm_5rm", "lower_1rm", "active_back_symptom")
PATTERN_GROUPS = ("axial", "upper")


@dataclass(frozen=True)
class GuardPatterns:
    """Taxonomy movement-pattern groups that select a recovery window."""

    axial: tuple[str, ...]
    upper: tuple[str, ...]


@dataclass(frozen=True)
class QualifyingSet:
    """RIR and rep bounds that make a working set a guard observation."""

    rir: int
    min_reps: int
    max_reps: int


@dataclass(frozen=True)
class RecoveryGuardConfig:
    """Lookback, qualifying set and recovery-window policy for the advisory guard."""

    lookback_days: int
    active_back_symptom_days: int
    windows: dict[str, int]
    patterns: GuardPatterns
    qualifying: QualifyingSet
    source_path: Path = Path()

    @classmethod
    def from_document(
        cls, raw: Mapping[str, Any], *, source: Path | None = None,
    ) -> RecoveryGuardConfig:
        """Build from an already-parsed document; every policy field is required."""
        if not isinstance(raw, Mapping):
            raise ValueError("recovery guard config must be an object")
        lookback = _required_int(raw, "lookback_days", minimum=1)
        symptom_days = _required_int(raw, "active_back_symptom_days", minimum=0)
        windows = _windows(raw)
        patterns = _patterns(raw)
        qualifying = _qualifying(raw)
        return cls(
            lookback_days=lookback,
            active_back_symptom_days=symptom_days,
            windows=windows,
            patterns=patterns,
            qualifying=qualifying,
            source_path=source or Path(),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> RecoveryGuardConfig:
        """Load the guard policy through the config layer and validate its patterns."""
        raw, source = config_io.load_yaml("recovery_guard", path)
        config = cls.from_document(raw, source=source)
        config.validate_against(exercises.taxonomy().entities)
        return config

    def validate_against(
        self, entities: Mapping[str, Mapping[str, Any]],
    ) -> None:
        """Reject pattern names the taxonomy does not define."""
        known = {
            str(props.get("pattern")) for props in entities.values()
            if isinstance(props, Mapping) and props.get("pattern") is not None
        }
        configured = set(self.patterns.axial) | set(self.patterns.upper)
        unknown = sorted(configured - known)
        if unknown:
            raise ValueError(
                "recovery guard patterns are not in the taxonomy: " + ", ".join(unknown)
            )

    def days(self, key: str) -> int:
        """Return a required configured calendar-day window, inclusive of the set day."""
        if key not in self.windows:
            raise ValueError(f"recovery guard config is missing window {key!r}")
        return int(self.windows[key])


def _required_int(raw: Mapping[str, Any], key: str, *, minimum: int) -> int:
    if key not in raw:
        raise ValueError(f"recovery guard config is missing {key!r}")
    value = raw[key]
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"recovery guard {key} must be an integer")
    if value < minimum:
        raise ValueError(f"recovery guard {key} must be at least {minimum}")
    return value


def _windows(raw: Mapping[str, Any]) -> dict[str, int]:
    windows = raw.get("windows_days")
    if not isinstance(windows, Mapping):
        raise ValueError("recovery guard config is missing windows_days")
    missing = [key for key in WINDOW_KEYS if key not in windows]
    extra = [str(key) for key in windows if key not in WINDOW_KEYS]
    if missing or extra:
        raise ValueError(
            "recovery guard windows_days must contain exactly "
            f"{list(WINDOW_KEYS)}; missing={missing}, unexpected={extra}"
        )
    return {key: _required_int(windows, key, minimum=1) for key in WINDOW_KEYS}


def _pattern_group(raw: Mapping[str, Any], group: str) -> tuple[str, ...]:
    patterns = raw.get("patterns")
    if not isinstance(patterns, Mapping):
        raise ValueError("recovery guard config is missing patterns")
    if group not in patterns:
        raise ValueError(f"recovery guard config is missing pattern group {group!r}")
    values = patterns[group]
    if not isinstance(values, (list, tuple)) or not values:
        raise ValueError(f"recovery guard pattern group {group!r} must be a non-empty list")
    if any(not isinstance(value, str) or not value for value in values):
        raise ValueError(f"recovery guard pattern group {group!r} must contain strings")
    return tuple(dict.fromkeys(str(value) for value in values))


def _patterns(raw: Mapping[str, Any]) -> GuardPatterns:
    patterns = raw.get("patterns")
    if not isinstance(patterns, Mapping):
        raise ValueError("recovery guard config is missing patterns")
    extra = [str(key) for key in patterns if key not in PATTERN_GROUPS]
    if extra:
        raise ValueError(f"recovery guard patterns has unexpected groups: {extra}")
    axial = _pattern_group(raw, "axial")
    upper = _pattern_group(raw, "upper")
    overlap = sorted(set(axial) & set(upper))
    if overlap:
        raise ValueError(f"recovery guard pattern groups overlap: {overlap}")
    return GuardPatterns(axial=axial, upper=upper)


def _qualifying(raw: Mapping[str, Any]) -> QualifyingSet:
    qualifying = raw.get("qualifying")
    if not isinstance(qualifying, Mapping):
        raise ValueError("recovery guard config is missing qualifying")
    keys = ("rir", "min_reps", "max_reps")
    missing = [key for key in keys if key not in qualifying]
    extra = [str(key) for key in qualifying if key not in keys]
    if missing or extra:
        raise ValueError(
            "recovery guard qualifying must contain exactly "
            f"{list(keys)}; missing={missing}, unexpected={extra}"
        )
    rir = _required_int(qualifying, "rir", minimum=0)
    min_reps = _required_int(qualifying, "min_reps", minimum=1)
    max_reps = _required_int(qualifying, "max_reps", minimum=min_reps)
    return QualifyingSet(rir=rir, min_reps=min_reps, max_reps=max_reps)


@dataclass(frozen=True)
class RecoveryGuardSet:
    """One recent qualifying set and its advisory window."""

    performed_on: str
    exercise_id: str
    session_id: str | None
    set_id: int | None
    reps: int
    load_kg: float | None
    region: str
    guard_until: str
    active: bool

    def as_dict(self) -> dict[str, Any]:
        """Plain-data form for the web/CLI payload."""
        return {
            "performed_on": self.performed_on,
            "exercise_id": self.exercise_id,
            "session_id": self.session_id,
            "set_id": self.set_id,
            "reps": self.reps,
            "load_kg": None if self.load_kg is None else round(self.load_kg, 2),
            "region": self.region,
            "guard_until": self.guard_until,
            "active": self.active,
        }


@dataclass(frozen=True)
class RecoveryGuardStatus:
    """The advisory guard state for a date."""

    status: str                 # clear | recent
    reason: str
    guard_until: str | None
    active_back_symptom: bool
    sets: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def as_dict(self) -> dict[str, Any]:
        """Plain-data form for the web/CLI payload."""
        return {
            "status": self.status,
            "reason": self.reason,
            "guard_until": self.guard_until,
            "active_back_symptom": self.active_back_symptom,
            "sets": list(self.sets),
        }


def region_for_exercise(
    exercise_id: str | None,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
    *,
    config: RecoveryGuardConfig | None = None,
) -> str:
    """Classify a lift for the guard by its taxonomy movement pattern."""
    if not exercise_id:
        return "unknown"
    if entities is None:
        entities = exercises.taxonomy().entities
    cfg = config if config is not None else RecoveryGuardConfig.load()
    entity = entities.get(str(exercise_id)) or {}
    pattern = entity.get("pattern")
    if pattern in cfg.patterns.axial:
        return "axial"
    if pattern in cfg.patterns.upper:
        return "upper"
    return "unknown"


def active_back_symptom(
    level: int | None,
    logged_on: str | None,
    on_date: str,
    config: RecoveryGuardConfig | None = None,
) -> bool:
    """Whether a recent positive back reading extends the lower/axial window."""
    cfg = config if config is not None else RecoveryGuardConfig.load()
    if level is None or int(level) <= 0 or not logged_on:
        return False
    try:
        days = (
            dt.date.fromisoformat(str(on_date))
            - dt.date.fromisoformat(str(logged_on))
        ).days
    except ValueError:
        return False
    return 0 <= days < cfg.active_back_symptom_days


def _active_back_symptom_from_store(
    conn, on_date: str, config: RecoveryGuardConfig,
) -> bool:
    symptom = queries.latest_symptom(conn, on_date)
    if not symptom:
        return False
    raw_level = symptom.get("level")
    level = None if raw_level is None else int(raw_level)
    return active_back_symptom(
        level,
        str(symptom["logged_on"]) if symptom.get("logged_on") else None,
        on_date,
        config,
    )


def _window_days(
    *,
    reps: int,
    region: str,
    active_back: bool,
    config: RecoveryGuardConfig,
) -> int:
    if region == "upper":
        return config.days("upper")
    if region == "unknown":
        return config.days("unknown")
    base = (
        config.days("lower_1rm")
        if reps == 1
        else config.days("lower_2rm_5rm")
    )
    if active_back:
        return max(config.days("active_back_symptom"), base)
    return base


def _guard_until(performed_on: str, days: int) -> str:
    """Return the first date on which the guard span has ended."""
    return (
        dt.date.fromisoformat(str(performed_on)) + dt.timedelta(days=max(1, days))
    ).isoformat()


def status_from_sets(
    sets: pd.DataFrame,
    on_date: str,
    *,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
    config: RecoveryGuardConfig | None = None,
    active_back: bool = False,
) -> RecoveryGuardStatus:
    """Evaluate the guard from already-enriched sets, reading no store."""
    cfg = config if config is not None else RecoveryGuardConfig.load()
    if sets is None or sets.empty:
        return RecoveryGuardStatus(
            "clear", "no recent qualifying primary-compound set", None,
            bool(active_back), (),
        )
    if entities is None:
        entities = exercises.taxonomy().entities
    cutoff = pd.Timestamp(on_date) - pd.Timedelta(days=cfg.lookback_days - 1)
    required = {"date", "exercise_id", "is_working_set", "rir", "reps", "e1rm_kg"}
    if not required.issubset(sets.columns):
        return RecoveryGuardStatus(
            "clear", "no recent qualifying primary-compound set", None,
            bool(active_back), (),
        )
    frame = sets.copy()
    frame["date"] = pd.to_datetime(frame["date"], errors="coerce")
    if "load_kg" not in frame.columns:
        frame["load_kg"] = None
    primary = {
        str(exercise_id)
        for exercise_id, props in entities.items()
        if props.get("primary_compound")
    }
    qualifying = cfg.qualifying
    frame = frame[
        frame["exercise_id"].astype(str).isin(primary)
        & frame["date"].notna()
        & (frame["date"] >= cutoff)
        & (frame["date"] <= pd.Timestamp(on_date))
        & frame["is_working_set"].astype(bool)
        & pd.to_numeric(frame["rir"], errors="coerce").eq(qualifying.rir)
        & pd.to_numeric(frame["reps"], errors="coerce").between(
            qualifying.min_reps, qualifying.max_reps,
        )
        & frame["e1rm_kg"].notna()
    ].copy()
    if frame.empty:
        return RecoveryGuardStatus(
            "clear", "no recent qualifying primary-compound set", None,
            bool(active_back), (),
        )
    rows: list[RecoveryGuardSet] = []
    for row in frame.sort_values(["date", "set_id"], kind="stable").to_dict("records"):
        performed = pd.Timestamp(row["date"]).date().isoformat()
        reps = int(row["reps"])
        region = region_for_exercise(str(row["exercise_id"]), entities, config=cfg)
        days = _window_days(
            reps=reps, region=region, active_back=bool(active_back), config=cfg,
        )
        until = _guard_until(performed, days)
        session_id = row.get("session_id")
        set_id = row.get("set_id")
        load = row.get("load_kg")
        rows.append(RecoveryGuardSet(
            performed_on=performed,
            exercise_id=str(row["exercise_id"]),
            session_id=None if session_id is None else str(session_id),
            set_id=None if set_id is None else int(set_id),
            reps=reps,
            load_kg=None if pd.isna(load) else float(load),
            region=region,
            guard_until=until,
            active=str(on_date) < until,
        ))
    # A set is active on the requested date when that date is before its guard end.
    active_rows = [row for row in rows if row.active]
    if active_rows:
        latest = max(active_rows, key=lambda item: (item.performed_on, item.guard_until))
        guard_until = max(item.guard_until for item in active_rows)
        reason = (
            f"RIR-{cfg.qualifying.rir} {latest.exercise_id} on {latest.performed_on}; "
            f"avoid another near-maximal exposure before {guard_until}"
        )
        status = "recent"
    else:
        guard_until = None
        reason = "no active recovery window"
        status = "clear"
    return RecoveryGuardStatus(
        status=status,
        reason=reason,
        guard_until=guard_until,
        active_back_symptom=bool(active_back),
        sets=tuple(row.as_dict() for row in reversed(rows)),
    )


def status(
    conn,
    on_date: str,
    *,
    config: RecoveryGuardConfig | None = None,
    entities: Mapping[str, Mapping[str, Any]] | None = None,
) -> RecoveryGuardStatus:
    """Evaluate the guard from the stored clean sets for one date."""
    cfg = config if config is not None else RecoveryGuardConfig.load()
    if entities is None:
        entities = exercises.taxonomy().entities
    start = (
        dt.date.fromisoformat(str(on_date))
        - dt.timedelta(days=cfg.lookback_days)
    ).isoformat()
    raw = queries.clean_sets(conn, start=start, end=on_date)
    frame = derived.enrich(raw, entities) if not raw.empty else raw
    active = _active_back_symptom_from_store(conn, on_date, cfg)
    return status_from_sets(
        frame, on_date, entities=entities, config=cfg, active_back=active,
    )

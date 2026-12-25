"""Advisory recovery guard derived from RIR-0 sets on primary compounds.

There is no exposure ledger: a qualifying set is a clean working set on a primary compound,
logged at RIR exactly 0 with 1-5 reps, so it also produces a valid e1RM observation. The guard
only reports that another near-maximal exposure should wait; it never changes a load, set or
RIR. Sets above five reps are ordinary hard training and are left to the existing readiness,
volume and fatigue rules.
"""

from __future__ import annotations

import datetime as dt
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pandas as pd

from strength_coach.features import derived
from strength_coach.store import queries
from strength_coach.utils import config_io, exercises

AXIAL_PATTERNS = {
    "hinge", "hinge_unilateral", "hinge_ballistic", "squat", "squat_unilateral",
    "erector_extension",
}
UPPER_PATTERNS = {
    "horizontal_push", "horizontal_push_bw", "vertical_push", "horizontal_pull",
    "vertical_pull", "elbow_flexion",
}


@dataclass(frozen=True)
class RecoveryGuardConfig:
    """Lookback and recovery-window policy for the advisory guard."""

    lookback_days: int = 7
    active_back_symptom_days: int = 14
    windows: dict[str, int] | None = None
    source_path: Path = Path()

    @classmethod
    def from_document(
        cls, raw: Mapping[str, Any] | None, *, source: Path | None = None,
    ) -> RecoveryGuardConfig:
        """Build from an already-parsed document so the core reads no file."""
        raw = raw or {}
        return cls(
            lookback_days=int(raw.get("lookback_days", 7)),
            active_back_symptom_days=int(raw.get("active_back_symptom_days", 14)),
            windows={str(k): int(v) for k, v in (raw.get("windows_hours") or {}).items()},
            source_path=source or Path(),
        )

    @classmethod
    def load(cls, path: str | Path | None = None) -> RecoveryGuardConfig:
        """Load the guard policy through the config layer."""
        raw, source = config_io.load_yaml("recovery_guard", path)
        return cls.from_document(raw, source=source)

    def hours(self, key: str, default: int) -> int:
        """Return a configured window in hours."""
        return int((self.windows or {}).get(key, default))


@dataclass(frozen=True)
class RecoveryGuardSet:
    """One recent qualifying RIR-0 set and its advisory window."""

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
    exercise_id: str | None, entities: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    """Classify a lift for the guard by its taxonomy movement pattern."""
    if not exercise_id:
        return "unknown"
    if entities is None:
        entities = exercises.taxonomy().entities
    entity = entities.get(str(exercise_id)) or {}
    pattern = entity.get("pattern")
    if pattern in AXIAL_PATTERNS:
        return "axial"
    if pattern in UPPER_PATTERNS:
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
    return 0 <= days <= cfg.active_back_symptom_days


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


def _window_hours(
    *,
    reps: int,
    region: str,
    active_back: bool,
    config: RecoveryGuardConfig,
) -> int:
    if region == "upper" or region == "unknown":
        return config.hours("upper", 24)
    base = (
        config.hours("lower_1rm", 48)
        if reps == 1
        else config.hours("lower_3rm_5rm", 24)
    )
    if active_back:
        return max(config.hours("active_back_symptom", 72), base)
    return base


def _guard_until(performed_on: str, hours: int) -> str:
    days = max(1, math.ceil(hours / 24))
    return (
        dt.date.fromisoformat(str(performed_on)) + dt.timedelta(days=days)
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
            "clear", "no recent RIR-0 primary-compound set", None,
            bool(active_back), (),
        )
    if entities is None:
        entities = exercises.taxonomy().entities
    cutoff = pd.Timestamp(on_date) - pd.Timedelta(days=cfg.lookback_days)
    required = {"date", "exercise_id", "is_working_set", "rir", "reps", "e1rm_kg"}
    if not required.issubset(sets.columns):
        return RecoveryGuardStatus(
            "clear", "no recent RIR-0 primary-compound set", None,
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
    frame = frame[
        frame["exercise_id"].astype(str).isin(primary)
        & frame["date"].notna()
        & (frame["date"] >= cutoff)
        & (frame["date"] <= pd.Timestamp(on_date))
        & frame["is_working_set"].astype(bool)
        & pd.to_numeric(frame["rir"], errors="coerce").eq(0)
        & pd.to_numeric(frame["reps"], errors="coerce").between(1, 5)
        & frame["e1rm_kg"].notna()
    ].copy()
    if frame.empty:
        return RecoveryGuardStatus(
            "clear", "no recent RIR-0 primary-compound set", None,
            bool(active_back), (),
        )
    rows: list[RecoveryGuardSet] = []
    for row in frame.sort_values(["date", "set_id"], kind="stable").itertuples(index=False):
        performed = pd.Timestamp(row.date).date().isoformat()
        reps = int(row.reps)
        region = region_for_exercise(str(row.exercise_id), entities)
        hours = _window_hours(
            reps=reps, region=region, active_back=bool(active_back), config=cfg,
        )
        until = _guard_until(performed, hours)
        rows.append(RecoveryGuardSet(
            performed_on=performed,
            exercise_id=str(row.exercise_id),
            session_id=str(row.session_id) if hasattr(row, "session_id") and row.session_id is not None else None,
            set_id=int(row.set_id) if hasattr(row, "set_id") and row.set_id is not None else None,
            reps=reps,
            load_kg=None if pd.isna(row.load_kg) else float(row.load_kg),
            region=region,
            guard_until=until,
            active=str(on_date) < until,
        ))
    # A set is active on the requested date when that date is before its guard end; the
    # performed-on comparison is only a guard for malformed future rows.
    active_rows = [row for row in rows if row.active]
    if active_rows:
        latest = max(active_rows, key=lambda item: (item.performed_on, item.guard_until))
        guard_until = max(item.guard_until for item in active_rows)
        reason = (
            f"RIR-0 {latest.exercise_id} on {latest.performed_on}; "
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

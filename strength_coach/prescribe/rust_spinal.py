"""Rust-owned weekly spinal cost and cap (issue #145)."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from typing import Any

from strength_coach.prescribe import rust_export, rust_prescriber, rust_read_only

_NAME = "spinal"
_NUMBER = (int, float)


@dataclass(frozen=True)
class SpinalContribution:
    session_id: str
    exercise_id: str
    sets: int
    intensity: float | None
    base_cost: float
    set_factor: float
    intensity_factor: float
    cost: float


@dataclass(frozen=True)
class WeeklySpinal:
    week: str
    cost: float
    cap: float
    contributions: tuple[SpinalContribution, ...]
    unknown_cost_exercises: tuple[str, ...]

    def weekly_costs(self) -> dict[str, Any]:
        """One week's entry in the shape `weekly_spinal_costs` returns."""
        return {
            "cost": self.cost,
            "exercises": Counter(row.exercise_id for row in self.contributions),
        }


def read_only_spinal(conn: Any, on_date: str) -> WeeklySpinal:
    """The ISO week of `on_date`, including that date's completed work."""
    result = rust_read_only.run(
        conn,
        on_date,
        name=_NAME,
        build=rust_export.build_read_only_spinal_document,
        runner=rust_prescriber.run_rust_spinal_cli,
    )
    rust_read_only.require(_NAME, result, {
        "week": str, "cost": _NUMBER, "cap": _NUMBER,
        "contributions": list, "unknown_cost_exercises": list,
    })
    rows = []
    for row in result["contributions"]:
        rust_read_only.require(_NAME, row, {
            "session_id": str, "exercise_id": str, "sets": int,
            "intensity": (*_NUMBER, type(None)), "base_cost": _NUMBER,
            "set_factor": _NUMBER, "intensity_factor": _NUMBER, "cost": _NUMBER,
        })
        rows.append(SpinalContribution(**{
            key: row[key] for key in SpinalContribution.__dataclass_fields__
        }))
    return WeeklySpinal(
        week=result["week"],
        cost=float(result["cost"]),
        cap=float(result["cap"]),
        contributions=tuple(rows),
        unknown_cost_exercises=tuple(result["unknown_cost_exercises"]),
    )

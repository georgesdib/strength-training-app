"""The first reference capability: a read-only training overview.

It composes the existing deterministic services and projects them into the canonical envelope. It
computes nothing itself: attendance, the performance ratio, the volume ledger and the deload state
are all produced by their owning modules.

Why the window is derived here rather than passed to attendance: the dashboard already uses the
same convention (7 * weeks - 1 days ending on the as-of date), and this capability deliberately
does not invent a second one.

What this capability does not do, by design:

* it does not return per-lift progression, VBT analysis or adherence detail (INT-2);
* it emits claim-level evidence items built from the owning services' payloads and source ids;
* it does not read symptom, injury or body-measurement values. Those fields are projected out of
  the dashboard payload even when present.
"""

from __future__ import annotations

import datetime as dt
import sqlite3
from dataclasses import dataclass

from strength_coach.features import programme, progress
from strength_coach.intelligence.capabilities._common import evidence_item, with_evidence
from strength_coach.intelligence.config import IntelligenceConfig
from strength_coach.intelligence.envelope import (
    Envelope,
    FactBlock,
    Period,
    Privacy,
)
from strength_coach.intelligence.errors import IntelligenceError
from strength_coach.intelligence.registry import (
    CAPABILITIES,
    CapabilityRequest,
    CapabilitySpec,
    payload_mapping,
    reject_unknown,
    require_date,
    require_int,
)
from strength_coach.intelligence.service import ExecutionContext

CAPABILITY_NAME = "get_training_overview"
CAPABILITY_VERSION = "1.1.0"
DEFAULT_WINDOW_WEEKS = 4
MAX_WINDOW_WEEKS = 52

MODULES = (
    "strength_coach.features.progress",
    "strength_coach.features.attendance",
    "strength_coach.features.volume",
    "strength_coach.features.programme.header",
    "strength_coach.store.queries",
)

UNITS = {"load": "kg", "duration": "min", "ratio": "ratio"}

LIMITATIONS = (
    "Attendance is target-based; no planned-session calendar exists (DEC-W7-01).",
    "The performance ratio is derived from formula e1RM, not a measured maximum (LIM-24).",
    "Per-lift progression and VBT analysis are separate capabilities (INT-2).",
    "Evidence is claim-level: source ids come from the owning services, not a row-by-row audit.",
)


@dataclass(frozen=True)
class OverviewRequest(CapabilityRequest):
    """Validated date and scope arguments for an athlete overview request."""

    as_of: dt.date
    window_weeks: int

    @classmethod
    def parse(
        cls, payload: object, *, config: IntelligenceConfig, today: dt.date
    ) -> OverviewRequest:
        data = payload_mapping(payload)
        reject_unknown(data, ("as_of", "window_weeks"))
        raw_as_of = data.get("as_of")
        as_of = today if raw_as_of is None else require_date(raw_as_of, "as_of")
        if as_of > today:
            raise IntelligenceError(
                "invalid_argument", "as_of must not be in the future", field="as_of"
            )
        if as_of.year < 2000:
            raise IntelligenceError(
                "invalid_argument", "as_of is outside the supported range", field="as_of"
            )
        weeks = require_int(
            data.get("window_weeks", DEFAULT_WINDOW_WEEKS),
            "window_weeks",
            minimum=1,
            maximum=MAX_WINDOW_WEEKS,
        )
        if weeks * 7 > config.max_window_days:
            raise IntelligenceError(
                "invalid_argument",
                f"window_weeks exceeds the configured {config.max_window_days}-day window limit",
                field="window_weeks",
            )
        return cls(as_of=as_of, window_weeks=weeks)

    def to_mapping(self) -> dict[str, object]:
        return {"as_of": self.as_of.isoformat(), "window_weeks": self.window_weeks}


def _attendance_value(attendance: dict) -> dict[str, object]:
    """Project the attendance payload; symptom-derived fields never leave this function."""
    return {
        "completed": attendance.get("completed"),
        "target": attendance.get("target"),
        "pct": attendance.get("pct"),
        "target_shortfall": attendance.get("target_shortfall"),
        "families": attendance.get("families"),
        "session_types": attendance.get("session_types"),
        "duration": attendance.get("duration"),
    }


def _deload_value(state: dict[str, object]) -> dict[str, object]:
    """Project the canonical programme-header deload state into the overview."""
    value: dict[str, object] = {
        "active": state.get("status") in ("active", "suggested"),
        "reason": state.get("reason"),
        "trigger": state.get("trigger"),
        "block_week": state.get("calendar_week"),
    }
    evaluation = state.get("evaluation")
    if isinstance(evaluation, dict) and (
        evaluation.get("status") == "failed" or evaluation.get("failures")
    ):
        value["evaluation"] = evaluation
    return value


def overview(
    conn: sqlite3.Connection, request: OverviewRequest, execution: ExecutionContext
) -> Envelope:
    """Build the read-only overview envelope for the requested window.

    Each fact block names its basis, method and sample size; a block without enough data is
    gated as insufficient rather than reported as a zero. Nothing here prescribes or scores
    the athlete.
    """
    day = request.as_of.isoformat()
    weeks = request.window_weeks
    days = 7 * weeks
    start = (request.as_of - dt.timedelta(days=days - 1)).isoformat()

    # One dashboard read feeds every fact block, so attendance, coverage and performance are
    # computed from the same snapshot.
    dashboard = progress.dashboard(conn, day, weeks=weeks, include_session_ids=True)
    programme_header = programme.header(conn, day)

    attendance = dashboard["attendance"]
    coverage = dashboard["coverage"]
    performance = dashboard["performance"]
    volume = dashboard["volume"]
    volume_sessions = dashboard.get("volume_sessions") or []

    completed = int(attendance.get("completed") or 0)
    points = int(performance.get("n") or 0)

    from strength_coach.prescribe.resolver_settings import ResolverSettings

    volume_method = (
        "strength_coach.prescribe.rust_volume.read_only_volume_facts"
        if ResolverSettings.load(conn, day).rust_enabled
        else "strength_coach.features.volume.compute"
    )

    facts = {
        "attendance": FactBlock(
            value=_attendance_value(attendance),
            basis="derived",
            method="strength_coach.features.attendance.summary",
            unit=None,
            n=completed,
            note="Target-based, not a stored plan.",
        ),
        "feedback_coverage": FactBlock(
            value={
                "sessions": coverage.get("sessions"),
                "with_srpe": coverage.get("with_srpe"),
                "pct": coverage.get("pct"),
            },
            basis="derived",
            method="strength_coach.features.progress.dashboard",
            n=int(coverage.get("sessions") or 0),
            note="All completed sessions up to as_of, not only the window.",
        ),
        "strength_trend": FactBlock(
            value={
                "latest": performance.get("latest"),
                "median_ratio": performance.get("median_ratio"),
                "points": performance.get("points") or [],
            },
            basis="derived",
            method="strength_coach.features.progress.dashboard",
            unit="ratio",
            n=points,
            gate="signal" if points else "insufficient",
            note="Session median e1RM ratio versus the prior 84-day best for the same lift.",
        ),
        "volume": FactBlock(
            value=list(volume),
            basis="derived",
            method=volume_method,
            n=len(volume),
            note="Per-pattern weekly average against the configured landmarks.",
        ),
        "deload": FactBlock(
            value=_deload_value(programme_header["deload"]),
            basis="derived",
            method="strength_coach.features.programme.header",
            note="Scheduled and reactive triggers combined by the owning policy.",
        ),
    }

    attendance_item = evidence_item(
        source="attendance.summary",
        source_ids=attendance.get("session_ids") or (),
        start=start,
        end=day,
        value=facts["attendance"].value,
        rows=[
            {"session_id": identifier}
            for identifier in attendance.get("session_ids") or ()
        ],
        n=completed,
        limitations=LIMITATIONS,
    )
    coverage_item = evidence_item(
        source="progress.feedback_coverage",
        source_ids=(),
        start=start,
        end=day,
        value=facts["feedback_coverage"].value,
        rows=coverage,
        n=int(coverage.get("sessions") or 0),
        limitations=LIMITATIONS,
    )
    trend_item = evidence_item(
        source="strength_trend.e1rm",
        source_ids=[
            point.get("session_id")
            for point in performance.get("points") or []
            if point.get("session_id")
        ],
        start=start,
        end=day,
        value=facts["strength_trend"].value,
        rows=performance.get("points") or [],
        n=points,
        gate=facts["strength_trend"].gate,
        limitations=LIMITATIONS,
    )
    volume_item = evidence_item(
        source="volume.patterns",
        source_ids=volume_sessions,
        start=start,
        end=day,
        value=facts["volume"].value,
        rows=volume,
        n=len(volume),
        limitations=LIMITATIONS,
    )
    evidence = (
        attendance_item,
        coverage_item,
        trend_item,
        volume_item,
    )
    facts["attendance"] = with_evidence(facts["attendance"], [attendance_item])
    facts["feedback_coverage"] = with_evidence(
        facts["feedback_coverage"], [coverage_item]
    )
    facts["strength_trend"] = with_evidence(facts["strength_trend"], [trend_item])
    facts["volume"] = with_evidence(facts["volume"], [volume_item])

    missing: list[str] = []
    if completed == 0:
        missing.append("no completed sessions in the window")
    if attendance.get("target") is None:
        missing.append("no sessions-per-week target in the athlete profile")
    if points == 0:
        missing.append("no comparable e1RM observations in the window")
    if not volume:
        missing.append("no recorded working sets in the window")

    return Envelope(
        capability=CAPABILITY_NAME,
        version=CAPABILITY_VERSION,
        status="ok" if completed else "no_data",
        as_of=day,
        period=Period(start=start, end=day, days=days, weeks=weeks, timezone=execution.timezone),
        units=UNITS,
        facts=facts,
        evidence=evidence,
        observations=(),
        coverage={
            "weeks": weeks,
            "window_days": days,
            "completed_sessions": completed,
            "volume_patterns": len(volume),
            "performance_points": points,
        },
        missing=tuple(missing),
        limitations=LIMITATIONS,
        quality_flags=(),
        privacy=Privacy(
            classification="training",
            excluded_fields=(
                "symptom level",
                "injury-free weeks",
                "session notes",
                "body measurements",
            ),
            redactions=(
                "symptom fields removed from the attendance payload",
            ),
        ),
        provenance=execution.provenance(
            capability=CAPABILITY_NAME,
            version=CAPABILITY_VERSION,
            arguments=request.to_mapping(),
            modules=MODULES,
        ),
        generated_at=execution.generated_at,
    )


CAPABILITIES.register(
    CapabilitySpec(
        name=CAPABILITY_NAME,
        version=CAPABILITY_VERSION,
        summary=(
            "Read-only overview of attendance, volume and performance ratio "
            "for a window of 1-52 weeks ending on a training date."
        ),
        request_type=OverviewRequest,
        handler=overview,
    )
)

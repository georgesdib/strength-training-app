"""Read-only daily coaching cue for Today and the iOS reminder.

The cue restates a decision or fact the server already owns: readiness, the
issued plan's notes, and attendance. It never changes a plan and it is not a
second training rule. There is no logging here; the route logs the request as
usual. The cue is chosen once and rendered by the client; the client must not
re-rank or reinterpret it.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Mapping
from typing import Any

from strength_coach.features import attendance as attendance_feature

CORE_LABELS = {
    "sleep": "Sleep",
    "energy": "Energy",
    "mood": "Mood",
    "stress": "Stress",
    "soreness": "Soreness",
}

GROUP_LABELS = {
    "quads": "Quads",
    "hamstrings": "Hamstrings",
    "glutes": "Glutes",
    "calves": "Calves",
    "horizontal_push": "Push",
    "vertical_push": "Overhead press",
    "horizontal_pull": "Pull",
    "vertical_pull": "Vertical pull",
    "hinge": "Hinge",
    "core": "Core",
    "arms": "Arms",
    "shoulders": "Shoulders",
}

MAX_TITLE = 50
MAX_BODY = 300


def daily(
    conn,
    *,
    on_date: str,
    readiness: Mapping[str, Any] | None,
    plan: Mapping[str, Any] | None,
    programme: Mapping[str, Any] | None,
    active_session: bool = False,
) -> dict[str, Any] | None:
    """Build today's cue, with the current week's attendance as context."""
    day = dt.date.fromisoformat(on_date)
    week_start = day - dt.timedelta(days=day.weekday())
    cue = cue_for(
        on_date=on_date,
        readiness=readiness,
        plan=plan,
        programme=programme,
        active_session=active_session,
    )
    if cue is not None:
        return cue
    # Attendance is the last resort: do not read the week when a safety, readiness
    # or plan cue already answers the question.
    attendance = attendance_feature.summary(
        conn, start=week_start, end=day, weeks=1, as_of=on_date
    )
    return cue_for(
        on_date=on_date,
        readiness=readiness,
        plan=plan,
        programme=programme,
        attendance=attendance,
        active_session=active_session,
    )


def cue_for(
    *,
    on_date: str,
    readiness: Mapping[str, Any] | None,
    plan: Mapping[str, Any] | None,
    programme: Mapping[str, Any] | None,
    attendance: Mapping[str, Any] | None = None,
    active_session: bool = False,
) -> dict[str, Any] | None:
    """The one cue that may be shown today, or None when nothing needs saying.

    Pure: every input is a server-produced mapping, so the decision is testable
    without a database. Priority is safety, readiness, the plan's own training
    decision, then attendance.
    """
    notes = (plan or {}).get("notes") or {}
    issues = (plan or {}).get("issues") or []
    programme = programme or {}
    flags = _context_flags(readiness)

    # Safety is evaluated before anything routine. A missing or partial readiness entry must
    # never hide an illness flag, an active injury, a constraint veto or a deload already in
    # force, and a session in progress must not say "finish strong" over one of them either.
    if "illness" in flags:
        return _cue(
            "recover_illness",
            "Recover today",
            "You flagged illness. Skip the session and get well; the plan can wait.",
            on_date,
        )
    if _injury_active(notes) or bool(notes.get("back_flare")):
        return _cue(
            "recover_injury",
            "Recover today",
            "Your injury signal is active. Follow the plan's adjusted session and do not push through it.",
            on_date,
        )
    if any(str(issue).startswith("CONSTRAINT_VETO:") for issue in issues):
        return _cue(
            "recover_constraint",
            "Recover today",
            "A stored constraint blocks part of today's plan. Do what the plan allows and do not work around it.",
            on_date,
        )
    if _deload_active(programme, notes):
        return _cue(
            "recover_deload",
            "Deload day",
            "The plan is backing off this week. Keep it easy; the work is the recovery.",
            on_date,
        )
    if _deload_evaluation_failed(programme):
        # The reactive deload check is a safety input. When it cannot run, "nothing found" is
        # not "nothing to find", so a positive training push is withheld rather than assumed.
        return _cue(
            "deload_evaluation_failed",
            "Safety check unavailable",
            "The deload safety check could not run today. Keep the session as written and do "
            "not add work until it can.",
            on_date,
        )

    if active_session:
        return _cue(
            "session_in_progress",
            "Session in progress",
            "You are already training. Finish strong.",
            on_date,
        )

    flag = _readiness_flag(readiness)
    if flag == "missing":
        return _cue(
            "readiness_missing",
            "Log readiness first",
            "Readiness is not logged yet. Two minutes now and today's session is ready.",
            on_date,
        )
    if flag == "partial":
        return _cue(
            "readiness_partial",
            "Finish readiness",
            "You logged part of today's readiness. Add the missing answers and the session can be scored.",
            on_date,
        )

    limiting = _limiting_core(readiness)
    if limiting is not None:
        field, value = limiting
        label = CORE_LABELS[field]
        return _cue(
            f"readiness_{field}_low",
            f"{label} is the limiter",
            _readiness_body(field, value),
            on_date,
        )
    score = _number(((readiness or {}).get("score") or {}).get("score"))
    if score is not None and score < 0.50:
        return _cue(
            "readiness_low",
            "Readiness is low",
            "Keep the session as written and protect recovery tonight; today is not the day to add work.",
            on_date,
        )

    top_set = (plan or {}).get("top_set") or {}
    if top_set.get("status") == "applied":
        return _cue(
            "plan_top_set",
            "Top set day",
            _top_set_body(top_set),
            on_date,
        )

    under = notes.get("under_mev") or {}
    if under.get("applied"):
        label = _group_label(under.get("changes"))
        return _cue(
            "training_volume_under",
            f"{label} volume is low",
            f"You have been under target on {label.lower()}. Today's plan adds a set — "
            "finish every set and show me you can push.",
            on_date,
        )

    if attendance:
        target = _number(attendance.get("target"))
        completed = _number(attendance.get("completed"))
        shortfall = _number(attendance.get("target_shortfall"))
        if (
            target is not None
            and completed is not None
            and shortfall is not None
            and shortfall > 0
            and completed < target
        ):
            return _cue(
                "training_attendance",
                "Close the week",
                f"You have done {_format(completed)} of {_format(target)} sessions this week. "
                f"{_format(shortfall)} to go — I want to see you close it.",
                on_date,
            )

    return None


def _cue(reason_code: str, title: str, body: str, valid_until: str) -> dict[str, Any]:
    """One cue. `valid_until` is the last day the exact wording stays true.

    It is the client's reuse boundary for later reminders, not a "the week is still on"
    flag. A cue that names today's plan, today's counts or a decision still to be taken is
    therefore scoped to its own day: tomorrow's reminder must not quote it.
    """
    return {
        "reason_code": reason_code,
        "title": _fit(title, MAX_TITLE),
        "body": _fit(body, MAX_BODY),
        "valid_until": valid_until,
    }


def _fit(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _readiness_flag(readiness: Mapping[str, Any] | None) -> str:
    if readiness is None:
        return "missing"
    if readiness.get("known") is False:
        return "missing"
    status = str(((readiness.get("score") or {}).get("status")) or "unknown")
    if status == "unknown":
        return "missing"
    if status == "insufficient":
        return "partial"
    return "ready"


def _context_flags(readiness: Mapping[str, Any] | None) -> set[str]:
    if not readiness:
        return set()
    flags = readiness.get("context_flags")
    if flags is None:
        flags = (readiness.get("score") or {}).get("context_flags")
    return {str(flag) for flag in (flags or [])}


def _injury_active(notes: Mapping[str, Any]) -> bool:
    signal = notes.get("injury_signal") or {}
    return bool(signal.get("active_regions"))


def _deload_active(programme: Mapping[str, Any], notes: Mapping[str, Any]) -> bool:
    """Whether a deload is actually in force, never merely proposed.

    `notes["deload"]` is the issued plan's own marker: the reduction was applied. The
    programme header separates "active" from "suggested"; "suggested" means a scheduled
    deload is due and the athlete has not accepted it, so it must not be described as done.
    """
    if notes.get("deload"):
        return True
    deload = programme.get("deload") or {}
    return str(deload.get("status") or "") == "active"


def _deload_evaluation_failed(programme: Mapping[str, Any]) -> bool:
    evaluation = (programme.get("deload") or {}).get("evaluation") or {}
    return str(evaluation.get("status") or "") == "failed"


def _limiting_core(readiness: Mapping[str, Any] | None) -> tuple[str, float] | None:
    components = ((readiness or {}).get("score") or {}).get("components") or []
    candidates: list[tuple[str, float, float]] = []
    for component in components:
        field = str(component.get("field") or "")
        if field not in CORE_LABELS:
            continue
        value = _number(component.get("value"))
        normalised = _number(component.get("normalised"))
        if value is None or normalised is None:
            continue
        if value <= 2:
            candidates.append((field, value, normalised))
    if not candidates:
        return None
    field, value, _ = min(candidates, key=lambda row: row[2])
    return field, value


def _readiness_body(field: str, value: float) -> str:
    amount = _format(value)
    if field == "sleep":
        return f"Sleep was {amount}/5. Keep the session as written and get an early night."
    if field == "stress":
        return f"Stress was {amount}/5. Keep the session short and breathe."
    if field == "soreness":
        return f"Soreness was {amount}/5. The plan already backs off; do not add sets."
    if field == "energy":
        return f"Energy was {amount}/5. Fuel up and keep the plan as written."
    return f"Mood was {amount}/5. Get the session done; it usually helps."


def _top_set_body(top_set: Mapping[str, Any]) -> str:
    load = _number(top_set.get("top_set_load_kg"))
    rir = _number(top_set.get("top_set_rir"))
    if load is None:
        return "Take the top set, then finish the back-offs."
    text = f"{_format(load)} kg"
    if rir is not None:
        text += f" at RIR {_format(rir)}"
    return f"{text}. Take it, then finish the back-offs."


def _group_label(changes: Any) -> str:
    if isinstance(changes, (list, tuple)) and changes:
        first = str(changes[0])
        key = first.split(":", 1)[0]
        if key:
            return GROUP_LABELS.get(key, key.replace("_", " ").title())
    return "Volume"


def _number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _format(value: float) -> str:
    return str(int(value)) if float(value) == round(float(value)) else f"{float(value):.1f}"

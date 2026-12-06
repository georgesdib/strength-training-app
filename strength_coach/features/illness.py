"""Illness episodes: an append-only start/end state, never a daily checkbox.

Illness is the one readiness context that changes behaviour: while an episode is active the
coaching cue asks the athlete to recover, and the prescription path will not issue a normal
session without an explicit choice. The state is deliberately separate from symptoms (which
are regional, DEC-SYMPTOM-03) and from the readiness score (the 1-5 fields already describe
how bad the day feels).
"""

from __future__ import annotations

import datetime as dt

from strength_coach.store import queries, repositories


def _day(value: str | dt.date) -> dt.date:
    if isinstance(value, dt.date):
        return value
    return dt.date.fromisoformat(str(value)[:10])


def state(conn, on_date: str | dt.date) -> dict:
    """The illness state in force on a date.

    The latest event at or before the date decides it: a start is active, an end is not.
    An episode does not expire on its own; the athlete ends it.
    """
    day = _day(on_date)
    event = queries.latest_illness_event(conn, day.isoformat())
    if event is None or str(event["kind"]) != "start":
        return {"active": False, "started_on": None, "day_count": 0}
    started = _day(event["on_date"])
    return {
        "active": True,
        "started_on": started.isoformat(),
        "day_count": max(1, (day - started).days + 1),
    }


def start(conn, on_date: str | dt.date, note: str | None = None) -> str:
    """Append a start event. Refuses to start a second active episode."""
    day = _day(on_date)
    if state(conn, day)["active"]:
        raise ValueError("an illness episode is already active")
    return repositories.append_illness_event(
        conn, on_date=day.isoformat(), kind="start", note=note
    )


def end(conn, on_date: str | dt.date, note: str | None = None) -> str:
    """Append an end event. Refuses when no episode is active."""
    day = _day(on_date)
    if not state(conn, day)["active"]:
        raise ValueError("no active illness episode to end")
    return repositories.append_illness_event(
        conn, on_date=day.isoformat(), kind="end", note=note
    )


def history(conn, *, start: str | None = None, end: str | None = None) -> list[dict]:
    """The start/end events, oldest first, for the audit trail."""
    return queries.illness_events(conn, start=start, end=end)

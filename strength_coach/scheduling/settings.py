"""Persistent daily wall-clock settings for the three app-owned background jobs."""

from __future__ import annotations

import re

from strength_coach.scheduling import store as due_store
from strength_coach.store import db

DEFAULT_TIMES: dict[str, str] = {
    due_store.JOB_ANALYTICS: "03:15",
    due_store.JOB_CARDIO_LINK: "03:30",
    due_store.JOB_PLAN_PREGENERATION: "02:00",
}

_TIME_PATTERN = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")


def parse_time_of_day(value: str) -> tuple[int, int]:
    """Validate and split a 24-hour ``HH:MM`` Europe/London wall-clock value."""
    if not isinstance(value, str) or not _TIME_PATTERN.fullmatch(value.strip()):
        raise ValueError("time must be a 24-hour HH:MM value")
    hour, minute = value.strip().split(":", 1)
    return int(hour), int(minute)


def _validate(job_key: str, value: str) -> str:
    if job_key not in DEFAULT_TIMES:
        raise ValueError(f"unknown background job {job_key!r}")
    value = value.strip() if isinstance(value, str) else ""
    hour, minute = parse_time_of_day(value)
    if job_key == due_store.JOB_PLAN_PREGENERATION and hour >= 22:
        raise ValueError(
            "plan pre-generation must be before 22:00 Europe/London "
            "so today's issued plan has not expired"
        )
    return f"{hour:02d}:{minute:02d}"


def configured_time(conn, job_key: str) -> str:
    """Return the saved daily time, or the built-in default when nothing is saved."""
    row = conn.execute(
        "SELECT time_of_day FROM scheduler_setting WHERE job_key = ?", (job_key,),
    ).fetchone()
    return str(row["time_of_day"]) if row is not None else DEFAULT_TIMES[job_key]


def configured_times(conn) -> dict[str, str]:
    """All three daily times, including defaults for jobs not explicitly configured."""
    saved = {
        str(row["job_key"]): str(row["time_of_day"])
        for row in conn.execute("SELECT job_key, time_of_day FROM scheduler_setting")
    }
    return {
        job_key: saved.get(job_key, DEFAULT_TIMES[job_key])
        for job_key in due_store.ALL_JOBS
    }


def set_time(conn, job_key: str, value: str) -> str:
    """Save one validated daily time; callers are responsible for rescheduling the row."""
    normalized = _validate(job_key, value)
    when = due_store.iso(due_store.utc_now())
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO scheduler_setting (job_key, time_of_day, updated_at) "
            "VALUES (?, ?, ?) "
            "ON CONFLICT(job_key) DO UPDATE SET "
            "  time_of_day = excluded.time_of_day, updated_at = excluded.updated_at",
            (job_key, normalized, when),
        )
    return normalized

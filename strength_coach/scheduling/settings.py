"""Persistent daily wall-clock settings for the app-owned background jobs."""

from __future__ import annotations

import logging
import re

from strength_coach.scheduling import store as due_store
from strength_coach.store import db

LOGGER = logging.getLogger(__name__)

DEFAULT_TIMES: dict[str, str] = {
    due_store.JOB_ANALYTICS: "03:15",
    due_store.JOB_CARDIO_LINK: "03:30",
    due_store.JOB_PLAN_PREGENERATION: "02:00",
    # Half an hour before plan pre-generation, so the narrow deload
    # derivation the programme header reads is already derived for
    # today when the day's plan and first header render happen.
    due_store.JOB_DELOAD_CACHE_WARM: "01:30",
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
    if job_key == due_store.JOB_PLAN_PREGENERATION and (hour, minute) > (21, 0):
        raise ValueError(
            "plan pre-generation must be at least one hour before 22:00 Europe/London "
            "so today's plan is ready before the evening floor"
        )
    return f"{hour:02d}:{minute:02d}"


def configured_time(conn, job_key: str) -> str:
    """Return a valid saved daily time, or the built-in default.

    The table's CHECK is intentionally broad (hours 24-29 pass it), so every read validates
    the saved value. An invalid row logs a warning and falls back to the default instead of
    raising in the worker.
    """
    row = conn.execute(
        "SELECT time_of_day FROM scheduler_setting WHERE job_key = ?", (job_key,),
    ).fetchone()
    if row is None:
        return DEFAULT_TIMES[job_key]
    raw = str(row["time_of_day"])
    try:
        return _validate(job_key, raw)
    except ValueError:
        LOGGER.warning(
            "ignoring invalid saved time %r for %s; using default %s",
            raw, job_key, DEFAULT_TIMES[job_key],
        )
        return DEFAULT_TIMES[job_key]


def configured_times(conn) -> dict[str, str]:
    """All daily times, validating each saved row and falling back to defaults."""
    return {job_key: configured_time(conn, job_key) for job_key in due_store.ALL_JOBS}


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


def configured_enabled(conn, job_key: str) -> bool:
    """Whether one job's automatic runs are enabled; absent rows mean enabled."""
    row = conn.execute(
        "SELECT enabled FROM scheduler_setting WHERE job_key = ?", (job_key,),
    ).fetchone()
    if row is None:
        return True
    return int(row["enabled"]) == 1


def set_enabled(conn, job_key: str, enabled: bool) -> bool:
    """Turn automatic runs on or off, preserving the saved daily time.

    The scheduler's due/pending state is deliberately left intact: queued work runs after
    the job is enabled again, and a disabled job is skipped by the worker instead of losing
    the trigger. Enabling wakes the scheduler so overdue work starts promptly.
    """
    if job_key not in DEFAULT_TIMES:
        raise ValueError(f"unknown background job {job_key!r}")
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    when = due_store.iso(due_store.utc_now())
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO scheduler_setting (job_key, time_of_day, enabled, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(job_key) DO UPDATE SET "
            "  enabled = excluded.enabled, updated_at = excluded.updated_at",
            (job_key, DEFAULT_TIMES[job_key], 1 if enabled else 0, when),
        )
    if enabled:
        due_store.wake()
    return enabled

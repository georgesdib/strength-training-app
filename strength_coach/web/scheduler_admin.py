"""Browser administration for the app-owned background jobs."""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

from strength_coach.scheduling import jobs as scheduling_jobs
from strength_coach.scheduling import settings as schedule_settings
from strength_coach.scheduling import store as scheduling_store
from strength_coach.store import db

LONDON = ZoneInfo("Europe/London")

JOB_METADATA: dict[str, dict[str, str]] = {
    scheduling_store.JOB_ANALYTICS: {
        "label": "Analytics maintenance",
        "description": (
            "Rebuilds cached derived analytics families in bounded batches; readers fall back "
            "to on-demand while a family is not verified."
        ),
        "triggers": (
            "Runs after source-data or dependency changes, and daily as a safety pass."
        ),
    },
    scheduling_store.JOB_CARDIO_LINK: {
        "label": "Cardio linking",
        "description": (
            "Links imported external cardio workouts to strength sessions in an idempotent "
            "pass; per-workout retry state is preserved."
        ),
        "triggers": (
            "Runs on new external workouts, visibility changes and session mutations, and "
            "daily as a safety pass."
        ),
    },
    scheduling_store.JOB_PLAN_PREGENERATION: {
        "label": "Plan pre-generation",
        "description": (
            "Ensures today's issued plan exists for each active phone pairing and wakes the "
            "iOS plan dispatcher."
        ),
        "triggers": (
            "Runs only on its daily calendar; a later start catches up the same London day."
        ),
    },
    scheduling_store.JOB_DELOAD_CACHE_WARM: {
        "label": "Deload cache warm",
        "description": (
            "Derives today's narrow deload document through the warm Rust daemon so the "
            "programme header's deload state is already cached; a no-op while the Rust "
            "resolver is off. Any input change misses the input-hash cache and re-derives."
        ),
        "triggers": (
            "Runs only on its daily calendar, half an hour before plan pre-generation; "
            "a later start catches up the same London day."
        ),
    },
}


def _local_label(value: str | None) -> str | None:
    if not value:
        return None
    return scheduling_store.parse(str(value)).astimezone(LONDON).strftime("%Y-%m-%d %H:%M")


def _status(row: dict, now: dt.datetime) -> str:
    if row.get("lease_active"):
        return "running"
    if row.get("quarantined"):
        return "quarantined"
    retry_at = row.get("retry_at")
    if retry_at and scheduling_store.parse(str(retry_at)) > now:
        return "retrying"
    if row.get("pending_at"):
        return "queued"
    return "scheduled"


def jobs_status(conn) -> dict:
    """Serializable settings, next-run times and diagnostics for the Admin page."""
    now = scheduling_store.utc_now()
    snapshot = {
        str(row["job_key"]): row
        for row in scheduling_store.status_snapshot(conn, at=now)
    }
    configured = schedule_settings.configured_times(conn)
    jobs = []
    for job_key in scheduling_store.ALL_JOBS:
        row = snapshot.get(job_key, {})
        meta = JOB_METADATA[job_key]
        time_of_day = configured[job_key]
        enabled = schedule_settings.configured_enabled(conn, job_key)
        jobs.append({
            "job_key": job_key,
            **meta,
            "time_of_day": time_of_day,
            "default_time": schedule_settings.DEFAULT_TIMES[job_key],
            "custom_time": time_of_day != schedule_settings.DEFAULT_TIMES[job_key],
            "enabled": enabled,
            "status": _status(row, now) if enabled else "disabled",
            "calendar_at": row.get("calendar_at"),
            "next_run_local": _local_label(row.get("calendar_at")),
            "pending_at": row.get("pending_at"),
            "retry_at": row.get("retry_at"),
            "lease_active": bool(row.get("lease_active")),
            "quarantined": bool(row.get("quarantined")),
            "last_success_at": row.get("last_success_at"),
            "last_success_local": _local_label(row.get("last_success_at")),
            "last_error": row.get("last_error"),
        })
    return {"jobs": jobs, "now": scheduling_store.iso(now)}


def set_schedule(conn, job_key: str, time_of_day: str) -> dict:
    """Save one daily London time and move that job's next calendar occurrence to it."""
    if job_key not in schedule_settings.DEFAULT_TIMES:
        raise ValueError(f"unknown background job {job_key!r}")
    now = scheduling_store.utc_now()
    with db.transaction(conn):
        schedule_settings.set_time(conn, job_key, time_of_day)
        scheduling_store.ensure_jobs(conn, [job_key], at=now)
        next_at = scheduling_jobs.next_calendar_for(conn, job_key, now)
        conn.execute(
            "UPDATE scheduled_job SET calendar_at = ?, updated_at = ? WHERE job_key = ?",
            (scheduling_store.iso(next_at), scheduling_store.iso(now), job_key),
        )
    return jobs_status(conn)


def set_enabled(conn, job_key: str, enabled: object) -> dict:
    """Turn one job's automatic runs on or off and return the refreshed job list."""
    if not isinstance(enabled, bool):
        raise ValueError("enabled must be true or false")
    schedule_settings.set_enabled(conn, job_key, enabled)
    return jobs_status(conn)


def run_now(conn, job_key: str) -> dict:
    """Queue an immediate retry, clearing job/domain backoff and quarantine gates."""
    if job_key not in schedule_settings.DEFAULT_TIMES:
        raise ValueError(f"unknown background job {job_key!r}")
    if not schedule_settings.configured_enabled(conn, job_key):
        raise ValueError(
            f"background job {job_key!r} is disabled; enable it before running"
        )
    if scheduling_store.job_lease_active(conn, job_key):
        raise ValueError(
            f"background job {job_key!r} is running; retry after it finishes"
        )
    if not scheduling_store.retry_job(conn, job_key):
        scheduling_store.ensure_jobs(conn, [job_key])
        if not scheduling_store.retry_job(conn, job_key):
            raise ValueError("background job row is unavailable")
    scheduling_jobs.reset_domain_state(conn, job_key)
    return jobs_status(conn)

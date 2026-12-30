"""Durable due-state for the app-owned background jobs.

One row per job carries a calendar due time, an event-triggered pending time, a job-level
retry gate and a lease. The table is operational state only: it holds no training data and
can be cleared without losing history. A completion is guarded by the pending sequence so
an event that arrives while the job is running is not silently discarded.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Iterable
from typing import Any

from strength_coach.store import db

JOB_ANALYTICS = "analytics.core"
JOB_CARDIO_LINK = "cardio.link"
JOB_PLAN_PREGENERATION = "plan.pregenerate"
JOB_DELOAD_CACHE_WARM = "deload.cache_warm"
ALL_JOBS = (
    JOB_ANALYTICS,
    JOB_CARDIO_LINK,
    JOB_PLAN_PREGENERATION,
    JOB_DELOAD_CACHE_WARM,
)

Waker = Callable[[], None]
_waker: Waker | None = None


def utc_now() -> dt.datetime:
    """The current aware UTC instant."""
    return dt.datetime.now(dt.UTC)


def iso(value: dt.datetime) -> str:
    """Serialise an aware instant in the table's sortable ISO form."""
    return value.astimezone(dt.UTC).isoformat(timespec="seconds")


def parse(value: str) -> dt.datetime:
    """Parse a stored timestamp, including SQLite's optional Z suffix."""
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.UTC)
    return parsed.astimezone(dt.UTC)


def set_waker(waker: Waker | None) -> None:
    """Register the in-process callback used after a trigger; CLI writers have none."""
    global _waker
    _waker = waker


def wake() -> None:
    """Wake the registered scheduler thread when this process has one."""
    waker = _waker
    if waker is not None:
        waker()


def trigger(
    conn, job_key: str, *, at: dt.datetime | None = None,
) -> None:
    """Mark one job pending as soon as this transaction commits.

    The caller normally already holds the source-write transaction. A savepoint keeps the
    trigger atomic with it: a rolled-back source mutation does not leave work behind. The
    pending sequence increments on every trigger so a completion can tell whether another
    trigger arrived while its run was in flight.
    """
    when = iso(at or utc_now())
    with db.transaction(conn):
        conn.execute(
            "INSERT INTO scheduled_job (job_key, pending_at, pending_seq, updated_at) "
            "VALUES (?, ?, 1, ?) "
            "ON CONFLICT(job_key) DO UPDATE SET "
            "  pending_at = CASE "
            "    WHEN scheduled_job.pending_at IS NULL "
            "         OR excluded.pending_at < scheduled_job.pending_at "
            "    THEN excluded.pending_at ELSE scheduled_job.pending_at END, "
            "  pending_seq = scheduled_job.pending_seq + 1, "
            "  updated_at = excluded.updated_at",
            (job_key, when, when),
        )
    wake()


def ensure_jobs(
    conn, job_keys: Iterable[str] = ALL_JOBS, *, at: dt.datetime | None = None,
) -> None:
    """Create missing job rows and make a never-scheduled row due immediately.

    A job whose calendar was never set is treated as due: this catches up the former
    systemd timers on the first run after upgrade. Once a run succeeds its calendar is
    advanced, so the null-calendar branch happens once.
    """
    keys = list(dict.fromkeys(job_keys))
    if not keys:
        return
    placeholders = ", ".join("?" for _ in keys)
    rows = conn.execute(
        f"SELECT job_key, calendar_at FROM scheduled_job "
        f"WHERE job_key IN ({placeholders})",
        keys,
    ).fetchall()
    existing = {str(row["job_key"]): row["calendar_at"] for row in rows}
    missing = [key for key in keys if key not in existing]
    unscheduled = [key for key in keys if key in existing and existing[key] is None]
    if not missing and not unscheduled:
        return
    when = iso(at or utc_now())
    with db.transaction(conn):
        for key in missing:
            conn.execute(
                "INSERT OR IGNORE INTO scheduled_job "
                "(job_key, calendar_at, updated_at) VALUES (?, ?, ?)",
                (key, when, when),
            )
        for key in unscheduled:
            conn.execute(
                "UPDATE scheduled_job SET calendar_at = ?, updated_at = ? "
                "WHERE job_key = ? AND calendar_at IS NULL",
                (when, when, key),
            )


def due_jobs(
    conn, job_keys: Iterable[str], *, at: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Jobs that may run now, earliest due first; expired leases are reclaimable."""
    keys = list(job_keys)
    if not keys:
        return []
    when = iso(at or utc_now())
    placeholders = ", ".join("?" for _ in keys)
    rows = conn.execute(
        f"SELECT * FROM scheduled_job WHERE job_key IN ({placeholders}) "
        "  AND quarantine = 0 "
        "  AND (lease_owner IS NULL OR lease_expires_at IS NULL "
        "       OR lease_expires_at <= ?) "
        "  AND (retry_at IS NULL OR retry_at <= ?) "
        "  AND ((pending_at IS NOT NULL AND pending_at <= ?) "
        "       OR (calendar_at IS NOT NULL AND calendar_at <= ?)) "
        "ORDER BY CASE "
        "  WHEN pending_at IS NULL THEN calendar_at "
        "  WHEN calendar_at IS NULL THEN pending_at "
        "  WHEN pending_at < calendar_at THEN pending_at "
        "  ELSE calendar_at END, job_key",
        (*keys, when, when, when, when),
    ).fetchall()
    return [dict(row) for row in rows]


def claim_job(
    conn, job_key: str, owner: str, *, at: dt.datetime, lease_seconds: int,
) -> dict[str, Any] | None:
    """Atomically take one due job; None means it stopped being due or someone else won."""
    when = iso(at)
    expires = iso(at + dt.timedelta(seconds=lease_seconds))
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE scheduled_job SET lease_owner = ?, lease_expires_at = ?, "
            "  last_started_at = ?, updated_at = ? "
            "WHERE job_key = ? AND quarantine = 0 "
            "  AND (lease_owner IS NULL OR lease_expires_at IS NULL "
            "       OR lease_expires_at <= ?) "
            "  AND (retry_at IS NULL OR retry_at <= ?) "
            "  AND ((pending_at IS NOT NULL AND pending_at <= ?) "
            "       OR (calendar_at IS NOT NULL AND calendar_at <= ?))",
            (owner, expires, when, when, job_key, when, when, when, when),
        )
        if int(cursor.rowcount) != 1:
            return None
        row = conn.execute(
            "SELECT * FROM scheduled_job WHERE job_key = ?", (job_key,)
        ).fetchone()
    return dict(row) if row is not None else None


def finish_success(
    conn,
    job_key: str,
    *,
    owner: str,
    completed_at: dt.datetime,
    claimed_pending_seq: int,
    calendar_was_due: bool,
    next_calendar_at: dt.datetime | None,
    follow_up_at: dt.datetime | None,
) -> bool:
    """Publish a completed run, preserving any trigger that arrived during the work.

    The pending clear is compare-and-set on the sequence claimed at the start. A newer
    trigger leaves its pending time in place; otherwise a handler follow-up (for example a
    domain retry time) becomes the next pending time.
    """
    when = iso(completed_at)
    with db.transaction(conn):
        row = conn.execute(
            "SELECT * FROM scheduled_job WHERE job_key = ?", (job_key,)
        ).fetchone()
        if row is None or row["lease_owner"] != owner:
            return False
        if int(row["pending_seq"]) == int(claimed_pending_seq):
            pending = iso(follow_up_at) if follow_up_at is not None else None
        else:
            candidates = [value for value in (row["pending_at"], iso(follow_up_at)
                                              if follow_up_at is not None else None)
                          if value is not None]
            pending = min(candidates) if candidates else None
        calendar = row["calendar_at"]
        if calendar_was_due:
            calendar = iso(next_calendar_at) if next_calendar_at is not None else None
        cursor = conn.execute(
            "UPDATE scheduled_job SET pending_at = ?, calendar_at = ?, retry_at = NULL, "
            "  lease_owner = NULL, lease_expires_at = NULL, attempt_count = 0, "
            "  quarantine = 0, last_finished_at = ?, last_success_at = ?, "
            "  last_error = NULL, updated_at = ? "
            "WHERE job_key = ? AND lease_owner = ?",
            (pending, calendar, when, when, when, job_key, owner),
        )
        return int(cursor.rowcount) == 1


def finish_failure(
    conn,
    job_key: str,
    *,
    owner: str,
    completed_at: dt.datetime,
    error: str,
    retry_at: dt.datetime | None,
    max_attempts: int,
) -> dict[str, Any] | None:
    """Record a failed job run, keep its due basis and apply bounded retry.

    The job stays due (pending/calendar unchanged), but retry_at gates the next claim until
    its backoff expires. After max_attempts the row is quarantined until an operator clears
    it with the CLI.
    """
    when = iso(completed_at)
    with db.transaction(conn):
        row = conn.execute(
            "SELECT * FROM scheduled_job WHERE job_key = ?", (job_key,)
        ).fetchone()
        if row is None or row["lease_owner"] != owner:
            return None
        attempts = int(row["attempt_count"] or 0) + 1
        quarantine = 1 if attempts >= max_attempts else 0
        next_retry = None if quarantine or retry_at is None else iso(retry_at)
        conn.execute(
            "UPDATE scheduled_job SET retry_at = ?, lease_owner = NULL, "
            "  lease_expires_at = NULL, attempt_count = ?, quarantine = ?, "
            "  last_finished_at = ?, last_error = ?, updated_at = ? "
            "WHERE job_key = ? AND lease_owner = ?",
            (next_retry, attempts, quarantine, when, str(error)[:500], when,
             job_key, owner),
        )
        return {
            "job_key": job_key,
            "attempt_count": attempts,
            "quarantined": bool(quarantine),
            "retry_at": next_retry,
        }


def job_lease_active(conn, job_key: str, *, at: dt.datetime | None = None) -> bool:
    """Whether a worker currently holds a live lease for one job."""
    row = conn.execute(
        "SELECT lease_owner, lease_expires_at FROM scheduled_job WHERE job_key = ?",
        (job_key,),
    ).fetchone()
    if row is None or row["lease_owner"] is None:
        return False
    when = iso(at or utc_now())
    expires = row["lease_expires_at"]
    return expires is None or str(expires) > when


def retry_job(conn, job_key: str, *, at: dt.datetime | None = None) -> bool:
    """Clear backoff/quarantine and mark the job due now for an explicit operator retry."""
    if job_key not in ALL_JOBS:
        raise ValueError(f"unknown background job {job_key!r}")
    when = iso(at or utc_now())
    with db.transaction(conn):
        cursor = conn.execute(
            "UPDATE scheduled_job SET quarantine = 0, retry_at = NULL, "
            "  attempt_count = 0, "
            "  pending_at = CASE "
            "    WHEN pending_at IS NULL OR ? < pending_at THEN ? ELSE pending_at END, "
            "  pending_seq = pending_seq + 1, updated_at = ? "
            "WHERE job_key = ?",
            (when, when, when, job_key),
        )
        if int(cursor.rowcount) != 1:
            return False
    wake()
    return True


def status_snapshot(
    conn, *, at: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Serialisable job state for the CLI and diagnostics; no payloads or health data."""
    when = iso(at or utc_now())
    rows = conn.execute(
        "SELECT * FROM scheduled_job ORDER BY job_key"
    ).fetchall()
    snapshot: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["lease_active"] = bool(
            item["lease_owner"] is not None
            and (item["lease_expires_at"] is None or item["lease_expires_at"] > when)
        )
        item["quarantined"] = bool(item["quarantine"])
        snapshot.append(item)
    return snapshot

"""One in-process scheduler thread for the app-owned background jobs.

The thread consumes the durable due-state in :mod:`strength_coach.scheduling.store`.
It is deliberately separate from HTTP request threads and from the iOS plan dispatcher:
the dispatcher owns plan-request latency, while this loop owns time- and event-triggered
maintenance. Both share the server's CPU-job semaphore.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import threading
import time
import uuid
from collections.abc import Mapping

from strength_coach.scheduling import jobs, store
from strength_coach.scheduling import settings as schedule_settings
from strength_coach.store import db

LOGGER = logging.getLogger(__name__)

SCHEDULER_NAME = "background-job-scheduler"
IDLE_WAIT_SECONDS = 2.0
JOB_LEASE_SECONDS = 300
MAX_JOB_ATTEMPTS = 5
_BACKOFF_SECONDS = (60, 300, 1800, 7200)

_scheduler_lock = threading.Lock()
_scheduler: _Scheduler | None = None


def _owner() -> str:
    return f"{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _calendar_due(row: dict, at: dt.datetime) -> bool:
    calendar = row.get("calendar_at")
    return calendar is not None and str(calendar) <= store.iso(at)


def drain_jobs_once(
    db_path=None,
    slot: threading.Semaphore | None = None,
    *,
    specs: Mapping[str, jobs.JobSpec] | None = None,
    now: dt.datetime | None = None,
    lease_seconds: int = JOB_LEASE_SECONDS,
) -> bool:
    """Run at most one due job; True when a job was attempted.

    A CPU-heavy job whose shared slot is currently busy is skipped so a cheap due job
    (for example the 02:00 pre-generation enqueue) can still run. The slot is acquired
    before the claim and released in a finally block.
    """
    registry = specs if specs is not None else jobs.JOB_SPECS
    moment = now if now is not None else store.utc_now()
    target = db_path if db_path is not None else db.default_db_path()
    semaphore = slot if slot is not None else threading.Semaphore(1)
    with db.Store(target) as store_handle:
        conn = store_handle.connection
        store.ensure_jobs(conn, registry.keys(), at=moment)
        runnable = [
            key for key in registry
            if schedule_settings.configured_enabled(conn, key)
        ]
        due = store.due_jobs(conn, runnable, at=moment)
        for row in due:
            spec = registry.get(str(row["job_key"]))
            if spec is None:
                continue
            acquired = False
            if spec.uses_cpu_slot:
                if not semaphore.acquire(blocking=False):
                    continue
                acquired = True
            try:
                owner = _owner()
                claimed = store.claim_job(
                    conn, spec.key, owner, at=moment, lease_seconds=lease_seconds,
                )
                if claimed is None:
                    continue
                try:
                    outcome = spec.handler(conn, moment)
                except Exception as exc:
                    LOGGER.exception("background job %s failed", spec.key)
                    attempts = int(claimed["attempt_count"] or 0) + 1
                    if attempts >= MAX_JOB_ATTEMPTS:
                        retry_at = None
                    else:
                        delay = _BACKOFF_SECONDS[min(attempts - 1, len(_BACKOFF_SECONDS) - 1)]
                        retry_at = moment + dt.timedelta(seconds=delay)
                    result = store.finish_failure(
                        conn, spec.key, owner=owner, completed_at=moment,
                        error=str(exc), retry_at=retry_at,
                        max_attempts=MAX_JOB_ATTEMPTS,
                    )
                    LOGGER.warning("background job %s failure state: %s", spec.key, result)
                else:
                    if spec.key in schedule_settings.DEFAULT_TIMES:
                        next_calendar = (
                            jobs.next_calendar_for(conn, spec.key, moment)
                            if _calendar_due(claimed, moment) else None
                        )
                    else:
                        next_calendar = (
                            spec.next_calendar(moment) if _calendar_due(claimed, moment) else None
                        )
                    published = store.finish_success(
                        conn, spec.key, owner=owner, completed_at=moment,
                        claimed_pending_seq=int(claimed["pending_seq"]),
                        calendar_was_due=_calendar_due(claimed, moment),
                        next_calendar_at=next_calendar,
                        follow_up_at=outcome.follow_up_at,
                    )
                    if not published:
                        LOGGER.warning(
                            "background job %s lost its lease before publishing", spec.key,
                        )
                    else:
                        LOGGER.info(
                            "background job %s ran: %s", spec.key, outcome.detail,
                        )
                return True
            finally:
                if acquired:
                    semaphore.release()
    return False


class _Scheduler:
    """One scheduler thread bound to one database with its own wake and stop events."""

    def __init__(self, db_path, slot: threading.Semaphore) -> None:
        self.db_path = db_path
        self.slot = slot
        self.wake = threading.Event()
        self.stop = threading.Event()
        self.thread = threading.Thread(
            target=self._loop, name=SCHEDULER_NAME, daemon=True,
        )

    def _loop(self) -> None:
        while not self.stop.is_set():
            try:
                worked = drain_jobs_once(self.db_path, self.slot)
            except Exception:  # a scheduler that dies leaves all jobs stranded
                LOGGER.exception("background job scheduler iteration failed")
                worked = False
                time.sleep(1.0)
            if not worked:
                self.wake.wait(timeout=IDLE_WAIT_SECONDS)
                self.wake.clear()

    def is_alive(self) -> bool:
        return self.thread.is_alive()

    def start(self) -> None:
        self.thread.start()

    def signal_stop(self) -> None:
        self.stop.set()
        self.wake.set()

    def join(self, timeout: float) -> None:
        self.thread.join(timeout=timeout)


def _same_database(left, right) -> bool:
    return os.path.realpath(os.fspath(left)) == os.path.realpath(os.fspath(right))


def start_scheduler(db_path=None, slot: threading.Semaphore | None = None) -> None:
    """Start the scheduler for this database, replacing one watching a different file.

    Safe to call on startup: a live scheduler for the same database is woken, not
    duplicated; a live scheduler for another database is retired first. The current web
    process used to run analytics maintenance once after a web restart through systemd;
    that trigger is preserved here as a pending analytics event.
    """
    global _scheduler
    target = db_path if db_path is not None else db.default_db_path()
    semaphore = slot if slot is not None else threading.Semaphore(1)
    with _scheduler_lock:
        current = _scheduler
        if current is not None and current.is_alive() and _same_database(current.db_path, target):
            current.wake.set()
            return
        if current is not None:
            current.signal_stop()
        _scheduler = None
    if current is not None:
        current.join(timeout=IDLE_WAIT_SECONDS + 1.0)
    with _scheduler_lock:
        if _scheduler is not None and _scheduler.is_alive():
            _scheduler.wake.set()
            return
        scheduler = _Scheduler(target, semaphore)
        _scheduler = scheduler
        store.set_waker(scheduler.wake.set)
        scheduler.start()
    try:
        with db.Store(target) as handle:
            store.trigger(handle.connection, store.JOB_ANALYTICS)
    except Exception:
        LOGGER.exception("analytics startup trigger failed")


def scheduler_running() -> bool:
    """Whether the in-process scheduler thread is currently alive."""
    scheduler = _scheduler
    return scheduler is not None and scheduler.is_alive()


def stop_scheduler() -> None:
    """Stop the singleton scheduler; used on server shutdown and in tests."""
    global _scheduler
    with _scheduler_lock:
        scheduler = _scheduler
        _scheduler = None
    if scheduler is not None:
        scheduler.signal_stop()
        scheduler.join(timeout=IDLE_WAIT_SECONDS + 1.0)
    store.set_waker(None)

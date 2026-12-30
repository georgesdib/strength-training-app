"""Durable background scheduler: due state, leases, retries and job handlers."""

from __future__ import annotations

import datetime as dt
import threading

import pytest

from strength_coach.analytics import record_mutation
from strength_coach.scheduling import jobs
from strength_coach.scheduling import settings as schedule_settings
from strength_coach.scheduling import store as job_store
from strength_coach.scheduling.worker import (
    drain_jobs_once,
    scheduler_running,
    start_scheduler,
    stop_scheduler,
)
from strength_coach.store import cardio, db

NOW = dt.datetime(2026, 12, 24, 12, 0, tzinfo=dt.UTC)
PREGEN_NOW = dt.datetime(2026, 12, 20, 2, 0, tzinfo=dt.UTC)
STRENGTH = "HKWorkoutActivityTypeTraditionalStrengthTraining"


@pytest.fixture()
def store(tmp_path):
    opened = db.Store(tmp_path / "coach.db")
    try:
        yield opened
    finally:
        opened.close()


def _row(conn, key):
    return dict(conn.execute(
        "SELECT * FROM scheduled_job WHERE job_key = ?", (key,)
    ).fetchone())


def test_migration_seeds_the_four_jobs_without_a_due_time():
    with db.Store(":memory:") as opened:
        rows = opened.connection.execute(
            "SELECT job_key, calendar_at, pending_at FROM scheduled_job ORDER BY job_key"
        ).fetchall()
    assert [row["job_key"] for row in rows] == sorted(job_store.ALL_JOBS)
    assert all(row["calendar_at"] is None and row["pending_at"] is None for row in rows)


def test_trigger_coalesces_to_the_earliest_time_and_counts_each_event(store):
    conn = store.connection
    job_store.trigger(conn, job_store.JOB_CARDIO_LINK, at=NOW)
    job_store.trigger(conn, job_store.JOB_CARDIO_LINK, at=NOW + dt.timedelta(minutes=5))
    row = _row(conn, job_store.JOB_CARDIO_LINK)
    assert row["pending_at"] == job_store.iso(NOW)
    assert row["pending_seq"] == 2


def test_claim_is_single_flight_and_reclaims_an_expired_lease(store):
    conn = store.connection
    job_store.ensure_jobs(conn, [job_store.JOB_ANALYTICS], at=NOW)
    first = job_store.claim_job(
        conn, job_store.JOB_ANALYTICS, "owner-1", at=NOW, lease_seconds=60,
    )
    assert first is not None
    assert job_store.claim_job(
        conn, job_store.JOB_ANALYTICS, "owner-2", at=NOW + dt.timedelta(seconds=30),
        lease_seconds=60,
    ) is None
    assert job_store.claim_job(
        conn, job_store.JOB_ANALYTICS, "owner-2", at=NOW + dt.timedelta(seconds=61),
        lease_seconds=60,
    ) is not None


def test_success_advances_the_calendar_and_keeps_a_trigger_from_during_the_run(store):
    conn = store.connection
    key = job_store.JOB_ANALYTICS
    job_store.ensure_jobs(conn, [key], at=NOW)
    claimed = job_store.claim_job(conn, key, "owner", at=NOW, lease_seconds=60)
    assert claimed is not None
    job_store.trigger(conn, key, at=NOW + dt.timedelta(seconds=5))
    next_calendar = NOW + dt.timedelta(days=1)
    assert job_store.finish_success(
        conn, key, owner="owner", completed_at=NOW + dt.timedelta(seconds=10),
        claimed_pending_seq=int(claimed["pending_seq"]),
        calendar_was_due=True, next_calendar_at=next_calendar,
        follow_up_at=None,
    )
    row = _row(conn, key)
    assert row["pending_at"] == job_store.iso(NOW + dt.timedelta(seconds=5))
    assert row["calendar_at"] == job_store.iso(next_calendar)
    assert row["pending_seq"] == int(claimed["pending_seq"]) + 1
    assert row["attempt_count"] == 0


def test_success_clears_pending_and_uses_the_handler_follow_up(store):
    conn = store.connection
    key = job_store.JOB_ANALYTICS
    job_store.ensure_jobs(conn, [key], at=NOW)
    connector = NOW + dt.timedelta(days=1)
    conn.execute(
        "UPDATE scheduled_job SET calendar_at = ? WHERE job_key = ?",
        (job_store.iso(connector), key),
    )
    job_store.trigger(conn, key, at=NOW)
    claimed = job_store.claim_job(conn, key, "owner", at=NOW, lease_seconds=60)
    assert claimed is not None
    follow_up = NOW + dt.timedelta(seconds=30)
    assert job_store.finish_success(
        conn, key, owner="owner", completed_at=NOW,
        claimed_pending_seq=int(claimed["pending_seq"]),
        calendar_was_due=False, next_calendar_at=None, follow_up_at=follow_up,
    )
    row = _row(conn, key)
    assert row["pending_at"] == job_store.iso(follow_up)
    assert row["calendar_at"] == job_store.iso(connector)


def test_failure_applies_backoff_then_quarantines(store):
    conn = store.connection
    key = job_store.JOB_ANALYTICS
    job_store.ensure_jobs(conn, [key], at=NOW)
    job_store.trigger(conn, key, at=NOW)
    claimed = job_store.claim_job(conn, key, "owner", at=NOW, lease_seconds=60)
    assert claimed is not None
    job_store.finish_failure(
        conn, key, owner="owner", completed_at=NOW, error="boom",
        retry_at=NOW + dt.timedelta(seconds=60), max_attempts=2,
    )
    row = _row(conn, key)
    assert row["attempt_count"] == 1 and row["quarantine"] == 0
    assert job_store.due_jobs(conn, [key], at=NOW + dt.timedelta(seconds=30)) == []
    assert job_store.due_jobs(conn, [key], at=NOW + dt.timedelta(seconds=61))

    second_at = NOW + dt.timedelta(seconds=61)
    second = job_store.claim_job(conn, key, "owner-2", at=second_at, lease_seconds=60)
    assert second is not None
    job_store.finish_failure(
        conn, key, owner="owner-2", completed_at=second_at, error="boom again",
        retry_at=None, max_attempts=2,
    )
    row = _row(conn, key)
    assert row["attempt_count"] == 2 and row["quarantine"] == 1
    assert job_store.due_jobs(conn, [key], at=second_at + dt.timedelta(days=1)) == []


def test_worker_runs_a_due_job_and_uses_its_follow_up(tmp_path):
    path = tmp_path / "coach.db"
    calls = []

    def handler(conn, now):
        calls.append(now)
        return jobs.JobOutcome(
            follow_up_at=now + dt.timedelta(seconds=30), detail="ok",
        )

    spec = jobs.JobSpec(
        "test.worker", handler, lambda now: now + dt.timedelta(days=1),
        uses_cpu_slot=True,
    )
    slot = threading.Semaphore(1)
    registry = {"test.worker": spec}
    assert drain_jobs_once(path, slot, specs=registry, now=NOW) is True
    assert calls == [NOW]
    with db.Store(path) as opened:
        row = _row(opened.connection, "test.worker")
    assert row["calendar_at"] == job_store.iso(NOW + dt.timedelta(days=1))
    assert row["pending_at"] == job_store.iso(NOW + dt.timedelta(seconds=30))

    slot.acquire()
    assert drain_jobs_once(
        path, slot, specs=registry, now=NOW + dt.timedelta(seconds=31),
    ) is False
    slot.release()
    assert drain_jobs_once(
        path, slot, specs=registry, now=NOW + dt.timedelta(seconds=31),
    ) is True
    assert len(calls) == 2


def test_worker_reschedules_from_the_saved_daily_time(tmp_path):
    path = tmp_path / "coach.db"
    with db.Store(path) as opened:
        schedule_settings.set_time(
            opened.connection, job_store.JOB_ANALYTICS, "04:45",
        )
    spec = jobs.JobSpec(
        job_store.JOB_ANALYTICS, lambda conn, now: jobs.JobOutcome(detail="ok"),
        jobs.next_analytics_calendar, uses_cpu_slot=False,
    )
    assert drain_jobs_once(
        path, threading.Semaphore(1), specs={spec.key: spec}, now=NOW,
    ) is True
    with db.Store(path) as opened:
        row = _row(opened.connection, job_store.JOB_ANALYTICS)
    assert row["calendar_at"] == job_store.iso(
        dt.datetime(2026, 12, 25, 4, 45, tzinfo=dt.UTC)
    )


def test_a_trigger_raised_during_a_job_is_not_lost(tmp_path):
    path = tmp_path / "coach.db"
    fired = []

    def handler(conn, now):
        if not fired:
            fired.append(True)
            job_store.trigger(conn, "test.worker", at=now)
        return jobs.JobOutcome(detail="ran")

    spec = jobs.JobSpec(
        "test.worker", handler, lambda now: now + dt.timedelta(days=1),
        uses_cpu_slot=False,
    )
    assert drain_jobs_once(
        path, threading.Semaphore(1), specs={"test.worker": spec}, now=NOW,
    ) is True
    with db.Store(path) as opened:
        row = _row(opened.connection, "test.worker")
    assert row["pending_at"] == job_store.iso(NOW)
    assert row["pending_seq"] == 1


def test_disabled_job_is_skipped_until_enabled(tmp_path):
    path = tmp_path / "coach.db"
    calls = []

    def handler(conn, now):
        calls.append(now)
        return jobs.JobOutcome(detail="ran")

    spec = jobs.JobSpec(
        job_store.JOB_ANALYTICS, handler, jobs.next_analytics_calendar,
        uses_cpu_slot=False,
    )
    with db.Store(path) as opened:
        schedule_settings.set_enabled(
            opened.connection, job_store.JOB_ANALYTICS, False,
        )
    assert drain_jobs_once(
        path, threading.Semaphore(1), specs={spec.key: spec}, now=NOW,
    ) is False
    assert calls == []
    with db.Store(path) as opened:
        assert schedule_settings.configured_enabled(
            opened.connection, job_store.JOB_ANALYTICS,
        ) is False
        schedule_settings.set_enabled(
            opened.connection, job_store.JOB_ANALYTICS, True,
        )
    assert drain_jobs_once(
        path, threading.Semaphore(1), specs={spec.key: spec}, now=NOW,
    ) is True
    assert calls == [NOW]


def test_record_mutation_marks_analytics_and_cardio_pending(store):
    conn = store.connection
    with db.transaction(conn):
        record_mutation(conn, "import", detail={"sessions": 1})
    assert _row(conn, job_store.JOB_ANALYTICS)["pending_at"] is not None
    assert _row(conn, job_store.JOB_CARDIO_LINK)["pending_at"] is not None


def test_visibility_route_marks_cardio_pending(store):
    from strength_coach.web.server import Handler

    conn = store.connection
    workout, _ = cardio.record_workout(
        conn,
        external_key=cardio.content_key(
            activity_type=STRENGTH,
            started_at="2026-12-24T08:00:00+00:00",
            ended_at="2026-12-24T08:40:00+00:00",
            duration_s=2400,
        ),
        origin="healthkit",
        activity_type=STRENGTH,
        started_at="2026-12-24T08:00:00+00:00",
        ended_at="2026-12-24T08:40:00+00:00",
        duration_s=2400,
        source_name="Watch",
        imported_at="2026-12-24T12:00:00+00:00",
    )
    conn.execute(
        "UPDATE scheduled_job SET pending_at = NULL, pending_seq = 0 "
        "WHERE job_key = ?", (job_store.JOB_CARDIO_LINK,),
    )
    response = Handler._set_workout_visibility(
        None, conn, {"workout_id": workout["external_workout_id"], "hidden": True},
    )
    assert response["hidden"] is True
    assert _row(conn, job_store.JOB_CARDIO_LINK)["pending_at"] is not None


def test_healthkit_workout_route_marks_cardio_pending(store):
    from strength_coach.web.server import Handler

    conn = store.connection
    handler = Handler.__new__(Handler)
    result = handler._ios_healthkit_workouts(conn, {}, {"workouts": [{
        "key": "a" * 64,
        "activity_type": STRENGTH,
        "started_at": "2026-12-24T18:00:00+00:00",
        "ended_at": "2026-12-24T19:00:00+00:00",
        "duration_s": 3600,
        "source_name": "Watch",
    }]})
    assert result["created"] == 1
    assert _row(conn, job_store.JOB_CARDIO_LINK)["pending_at"] is not None


def test_cardio_job_links_a_decided_workout(tmp_path):
    path = tmp_path / "coach.db"
    with db.Store(path) as opened:
        conn = opened.connection
        conn.execute(
            "INSERT INTO session (session_id, occurred_on, set_count, exercise_count, workout_id) "
            "VALUES ('s-1', '2026-12-24', 20, 4, 'w-1')"
        )
        conn.execute(
            "INSERT INTO workout_session (workout_id, for_date, session_type, status, "
            "plan_json, readiness_json, started_at, ended_at, duration_measured_s) "
            "VALUES ('w-1', '2026-12-24', 'A', 'completed', '{}', '{}', "
            "'2026-12-24T08:00:00+00:00', '2026-12-24T08:40:00+00:00', 2400)"
        )
        workout, _ = cardio.record_workout(
            conn,
            external_key=cardio.content_key(
                activity_type=STRENGTH,
                started_at="2026-12-24T08:01:00+00:00",
                ended_at="2026-12-24T08:39:00+00:00",
                duration_s=2280,
            ),
            origin="healthkit",
            activity_type=STRENGTH,
            started_at="2026-12-24T08:01:00+00:00",
            ended_at="2026-12-24T08:39:00+00:00",
            duration_s=2280,
            source_name="Watch",
            imported_at="2026-12-24T12:00:00+00:00",
        )
    registry = {job_store.JOB_CARDIO_LINK: jobs.JOB_SPECS[job_store.JOB_CARDIO_LINK]}
    assert drain_jobs_once(
        path, threading.Semaphore(1), specs=registry, now=NOW,
    ) is True
    with db.Store(path) as opened:
        link = cardio.active_link(opened.connection, workout["external_workout_id"])
    assert link is not None
    assert link["method"] == "interval_overlap"


def test_plan_pregeneration_job_queues_todays_plan(store):
    conn = store.connection
    conn.execute(
        "INSERT INTO ios_device (device_id, label, token_hash, created_at, kind, revoked_at) "
        "VALUES ('phone-1', 'iPhone', 'hash', '2026-12-01T00:00:00+00:00', 'phone', NULL)"
    )
    outcome = jobs.run_plan_pregeneration(conn, PREGEN_NOW)
    assert "created=1" in outcome.detail
    rows = conn.execute(
        "SELECT for_date, plan_origin FROM ios_issued_plan"
    ).fetchall()
    assert [(row["for_date"], row["plan_origin"]) for row in rows] == [
        ("2026-12-20", "pregenerated")
    ]


def test_pregen_calendar_uses_london_wall_clock_across_dst():
    before = dt.datetime(2026, 3, 29, 0, 30, tzinfo=dt.UTC)  # 00:30 GMT
    assert jobs.next_pregen_calendar(before) == dt.datetime(2026, 3, 29, 1, 0, tzinfo=dt.UTC)
    after = dt.datetime(2026, 3, 29, 1, 30, tzinfo=dt.UTC)  # 02:30 BST
    assert jobs.next_pregen_calendar(after) == dt.datetime(2026, 3, 30, 1, 0, tzinfo=dt.UTC)


def test_deload_cache_warm_is_registered_at_0130_before_pregeneration(store):
    key = job_store.JOB_DELOAD_CACHE_WARM
    assert key == "deload.cache_warm"
    assert key in job_store.ALL_JOBS
    spec = jobs.JOB_SPECS[key]
    assert spec.handler is jobs.run_deload_cache_warm
    # Cheap and time-critical like the pre-generation enqueue: it must
    # not queue behind a CPU-heavy turn and miss its pre-02:00 slot.
    assert spec.uses_cpu_slot is False
    assert schedule_settings.DEFAULT_TIMES[key] == "01:30"
    assert schedule_settings.configured_time(store.connection, key) == "01:30"
    # Winter (GMT): 01:30 London is 01:30 UTC, half an hour before pregen.
    before = dt.datetime(2026, 12, 20, 0, 0, tzinfo=dt.UTC)
    warm = jobs.next_deload_cache_warm_calendar(before)
    assert warm == dt.datetime(2026, 12, 20, 1, 30, tzinfo=dt.UTC)
    assert warm < jobs.next_pregen_calendar(before)
    # Strictly after now: at 01:30 the next occurrence is tomorrow.
    assert jobs.next_deload_cache_warm_calendar(warm) == dt.datetime(
        2026, 12, 21, 1, 30, tzinfo=dt.UTC
    )
    # Summer (BST): 01:30 London is 00:30 UTC, still before 02:00 London.
    summer = dt.datetime(2026, 6, 20, 23, 0, tzinfo=dt.UTC)  # 00:00 BST next day
    warm_summer = jobs.next_deload_cache_warm_calendar(summer)
    assert warm_summer == dt.datetime(2026, 6, 21, 0, 30, tzinfo=dt.UTC)
    assert warm_summer < jobs.next_pregen_calendar(summer)
    # The configured-time path the worker reschedules from agrees.
    assert jobs.next_calendar_for(store.connection, key, before) == warm
    # Spring-forward day: 01:30 London does not exist, so the shared
    # daily mechanism fires it once at the shifted instant (02:30 BST),
    # after that day's pre-generation. The header then derives on
    # demand; the input-hash cache means nothing stale can be served.
    spring = dt.datetime(2026, 3, 29, 0, 30, tzinfo=dt.UTC)  # 00:30 GMT
    assert jobs.next_deload_cache_warm_calendar(spring) == dt.datetime(
        2026, 3, 29, 1, 30, tzinfo=dt.UTC
    )


def test_a_nonexistent_dst_daily_time_fires_at_the_shifted_instant():
    before = dt.datetime(2026, 3, 29, 0, 30, tzinfo=dt.UTC)  # 00:30 GMT
    assert jobs._next_daily(before, 1, 30) == dt.datetime(
        2026, 3, 29, 1, 30, tzinfo=dt.UTC,
    )


def test_start_and_stop_scheduler_are_idempotent(tmp_path):
    path = tmp_path / "coach.db"
    start_scheduler(path)
    try:
        assert scheduler_running()
        start_scheduler(path)
        assert scheduler_running()
    finally:
        stop_scheduler()
    assert not scheduler_running()


def test_jobs_cli_can_retry_and_report(tmp_path, capsys):
    from strength_coach import cli

    path = str(tmp_path / "coach.db")
    with db.Store(path):
        pass
    assert cli.main(["--db", path, "jobs", "retry", job_store.JOB_ANALYTICS]) == 0
    assert "marked due now" in capsys.readouterr().out
    assert cli.main(["--db", path, "jobs", "status", "--json"]) == 0
    captured = capsys.readouterr().out
    assert "analytics.core" in captured
    assert '"enabled": true' in captured.lower()
    assert cli.main(["--db", path, "jobs", "disable", job_store.JOB_ANALYTICS]) == 0
    assert "disabled" in capsys.readouterr().out
    assert cli.main(["--db", path, "jobs", "retry", job_store.JOB_ANALYTICS]) == 2
    assert "disabled" in capsys.readouterr().out
    assert cli.main(["--db", path, "jobs", "enable", job_store.JOB_ANALYTICS]) == 0
    assert "enabled" in capsys.readouterr().out
    assert cli.main(["--db", path, "jobs", "status"]) == 0
    assert "enabled=True" in capsys.readouterr().out


def test_jobs_cli_refuses_retry_while_a_lease_is_active(tmp_path, capsys):
    from strength_coach import cli

    path = str(tmp_path / "coach.db")
    with db.Store(path) as store:
        conn = store.connection
        now = job_store.utc_now()
        job_store.ensure_jobs(conn, [job_store.JOB_ANALYTICS], at=now)
        conn.execute(
            "UPDATE scheduled_job SET lease_owner = 'worker', lease_expires_at = ?, "
            "pending_at = NULL WHERE job_key = ?",
            (job_store.iso(now + dt.timedelta(minutes=5)), job_store.JOB_ANALYTICS),
        )
        conn.commit()
    assert cli.main(["--db", path, "jobs", "retry", job_store.JOB_ANALYTICS]) == 2
    assert "running" in capsys.readouterr().out
    with db.Store(path) as store:
        row = store.connection.execute(
            "SELECT pending_at, lease_owner FROM scheduled_job WHERE job_key = ?",
            (job_store.JOB_ANALYTICS,),
        ).fetchone()
    assert row["pending_at"] is None
    assert row["lease_owner"] == "worker"

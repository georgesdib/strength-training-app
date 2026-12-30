"""Admin API and page for the app-owned background jobs."""

from __future__ import annotations

import datetime as dt
import json
import threading
import urllib.error
import urllib.request
from zoneinfo import ZoneInfo

import pytest

from strength_coach.scheduling import jobs as scheduling_jobs
from strength_coach.scheduling import settings as schedule_settings
from strength_coach.scheduling import store as scheduling_store
from strength_coach.store import db
from strength_coach.web import scheduler_admin
from strength_coach.web.server import create_server


@pytest.fixture
def server_path(tmp_path):
    path = tmp_path / "coach.db"
    db.Store(path).close()
    return path


@pytest.fixture
def server(server_path):
    httpd = create_server(server_path, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _get(base: str, path: str) -> tuple[int, str]:
    with urllib.request.urlopen(base + path) as response:
        return response.status, response.read().decode()


def _post(base: str, path: str, payload: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        base + path, data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode())
        finally:
            exc.close()


def _job(body: dict, key: str) -> dict:
    return next(job for job in body["jobs"] if job["job_key"] == key)


def test_scheduler_page_and_api_explain_the_four_jobs(server):
    status, body = _get(server, "/api/scheduler/jobs")
    assert status == 200
    data = json.loads(body)
    assert [job["job_key"] for job in data["jobs"]] == [
        "analytics.core", "cardio.link", "plan.pregenerate", "deload.cache_warm",
    ]
    analytics = _job(data, "analytics.core")
    assert analytics["label"] == "Analytics maintenance"
    assert analytics["time_of_day"] == "03:15"
    assert analytics["default_time"] == "03:15"
    assert "source-data" in analytics["triggers"]
    pregen = _job(data, "plan.pregenerate")
    assert pregen["time_of_day"] == "02:00"
    assert pregen["triggers"].startswith("Runs only on its daily calendar")
    warm = _job(data, "deload.cache_warm")
    assert warm["label"] == "Deload cache warm"
    assert warm["time_of_day"] == "01:30"
    assert warm["default_time"] == "01:30"
    assert "before plan pre-generation" in warm["triggers"]
    assert "no-op while the Rust resolver is off" in warm["description"]

    status, page = _get(server, "/")
    assert 'data-view="scheduler"' in page
    assert 'id="view-scheduler"' in page
    assert 'id="scheduler-jobs"' in page
    assert "Run now" in page
    status, script = _get(server, "/static/app.js")
    assert "/api/scheduler/jobs" in script
    assert "loadSchedulerJobs" in script
    assert "save-scheduler-time" in script
    assert "run-scheduler-job" in script
    assert "toggle-scheduler-job" in script
    assert "/enabled" in script


def test_scheduler_page_confirms_disabling_with_a_warning(server):
    status, script = _get(server, "/static/app.js")
    assert status == 200
    assert "window.confirm(\"Disable " in script
    assert "Today's plans will not be issued to paired phones" in script
    assert "Queued work is kept and runs after Enable." in script


def test_saving_a_time_moves_the_next_run(server):
    status, body = _post(
        server, "/api/scheduler/jobs/analytics.core/schedule", {"time": "04:45"},
    )
    assert status == 200
    job = _job(body, "analytics.core")
    assert job["time_of_day"] == "04:45"
    assert job["custom_time"] is True
    next_run = dt.datetime.fromisoformat(job["calendar_at"])
    assert next_run.astimezone(ZoneInfo("Europe/London")).strftime("%H:%M") == "04:45"


def test_pregen_time_must_leave_an_hour_before_the_plan_expiry(server, server_path):
    status, body = _post(
        server, "/api/scheduler/jobs/plan.pregenerate/schedule", {"time": "22:00"},
    )
    assert status == 400
    assert "before 22:00" in body["error"]
    for late in ("21:01", "21:30"):
        status, body = _post(
            server, "/api/scheduler/jobs/plan.pregenerate/schedule", {"time": late},
        )
        assert status == 400
        assert "before 22:00" in body["error"]
    status, body = _post(
        server, "/api/scheduler/jobs/analytics.core/schedule", {"time": "25:00"},
    )
    assert status == 400
    assert "HH:MM" in body["error"]
    with db.Store(server_path) as store:
        assert schedule_settings.configured_time(
            store.connection, "plan.pregenerate",
        ) == "02:00"


def test_pregen_time_allows_exactly_one_hour_before_expiry(server):
    status, body = _post(
        server, "/api/scheduler/jobs/plan.pregenerate/schedule", {"time": "21:00"},
    )
    assert status == 200
    assert _job(body, "plan.pregenerate")["time_of_day"] == "21:00"


def test_run_now_clears_quarantine_and_queues_the_job(server, server_path):
    key = "analytics.core"
    with db.Store(server_path) as store:
        store.connection.execute(
            "UPDATE scheduled_job SET quarantine = 1, retry_at = ?, attempt_count = 4 "
            "WHERE job_key = ?",
            (scheduling_store.iso(
                scheduling_store.utc_now() + dt.timedelta(hours=2)
            ), key),
        )
        store.connection.commit()
    status, body = _post(server, f"/api/scheduler/jobs/{key}/run", {})
    assert status == 200
    job = _job(body, key)
    assert job["quarantined"] is False
    assert job["retry_at"] is None
    assert job["pending_at"] is not None
    assert job["status"] == "queued"


def test_run_now_refuses_while_a_job_lease_is_active(server, server_path):
    key = "analytics.core"
    now = scheduling_store.utc_now()
    with db.Store(server_path) as store:
        conn = store.connection
        scheduling_store.ensure_jobs(conn, [key], at=now)
        conn.execute(
            "UPDATE scheduled_job SET lease_owner = 'worker', lease_expires_at = ?, "
            "pending_at = NULL WHERE job_key = ?",
            (scheduling_store.iso(now + dt.timedelta(minutes=5)), key),
        )
        conn.commit()
    status, body = _post(server, f"/api/scheduler/jobs/{key}/run", {})
    assert status == 400
    assert "running" in body["error"]
    with db.Store(server_path) as store:
        row = store.connection.execute(
            "SELECT pending_at, lease_owner FROM scheduled_job WHERE job_key = ?",
            (key,),
        ).fetchone()
    assert row["pending_at"] is None
    assert row["lease_owner"] == "worker"


def test_a_job_can_be_disabled_and_enabled_again(server):
    status, _ = _post(
        server, "/api/scheduler/jobs/analytics.core/schedule", {"time": "04:45"},
    )
    assert status == 200
    status, body = _post(
        server, "/api/scheduler/jobs/analytics.core/enabled", {"enabled": False},
    )
    assert status == 200
    job = _job(body, "analytics.core")
    assert job["enabled"] is False
    assert job["status"] == "disabled"
    assert job["time_of_day"] == "04:45"
    status, body = _post(server, "/api/scheduler/jobs/analytics.core/run", {})
    assert status == 400
    assert "disabled" in body["error"]
    status, body = _post(
        server, "/api/scheduler/jobs/analytics.core/enabled", {"enabled": True},
    )
    assert status == 200
    job = _job(body, "analytics.core")
    assert job["enabled"] is True
    assert job["status"] != "disabled"
    assert job["time_of_day"] == "04:45"


def test_enabled_switch_requires_a_boolean_and_a_known_job(server):
    status, body = _post(
        server, "/api/scheduler/jobs/analytics.core/enabled", {"enabled": "false"},
    )
    assert status == 400
    assert "true or false" in body["error"]
    status, body = _post(
        server, "/api/scheduler/jobs/unknown.job/enabled", {"enabled": False},
    )
    assert status == 400
    assert "unknown background job" in body["error"]


def test_invalid_saved_time_falls_back_to_the_default(server_path):
    key = "plan.pregenerate"
    with db.Store(server_path) as store:
        conn = store.connection
        schedule_settings.set_time(conn, key, "04:45")
        conn.execute(
            "UPDATE scheduler_setting SET time_of_day = '25:00' WHERE job_key = ?",
            (key,),
        )
        conn.commit()
        assert schedule_settings.configured_time(conn, key) == "02:00"
        job = _job(scheduler_admin.jobs_status(conn), key)
        assert job["time_of_day"] == "02:00"
        now = dt.datetime(2026, 12, 24, 12, 0, tzinfo=dt.UTC)
        next_at = scheduling_jobs.next_calendar_for(conn, key, now)
        assert next_at == dt.datetime(2026, 12, 25, 2, 0, tzinfo=dt.UTC)
        conn.execute(
            "UPDATE scheduler_setting SET time_of_day = '21:30' WHERE job_key = ?",
            (key,),
        )
        conn.commit()
        assert schedule_settings.configured_time(conn, key) == "02:00"


def test_configured_schedule_is_used_for_the_next_calendar(server_path):
    with db.Store(server_path) as store:
        conn = store.connection
        schedule_settings.set_time(conn, scheduling_store.JOB_ANALYTICS, "04:45")
        now = dt.datetime(2026, 12, 24, 12, 0, tzinfo=dt.UTC)
        assert scheduling_jobs.next_calendar_for(conn, "analytics.core", now) == dt.datetime(
            2026, 12, 25, 4, 45, tzinfo=dt.UTC,
        )

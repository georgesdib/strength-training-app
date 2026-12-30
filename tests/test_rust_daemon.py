"""Rust resolver daemon + narrow deload document (issue #126 item 1).

Pins the contracts the programme header relies on flag-on:

* the daemon lifecycle — handshake/schema fail-clear, restart
  once on crash/timeout, typed rejection without restart, cache
  hit/invalidation by input hash — against fake daemon binaries,
  so the lifecycle is tested without a Rust build;
* the narrow document's equivalence with the full prescription
  document's deload derivation on the synthetic corpus (real
  binary, same skip/require rule as the other Rust lanes): if
  the exporter's relevance bound dropped a row the derivation
  reads, the two derivations would disagree;
* the header wiring flag-on vs flag-off;
* the 01:30 ``deload.cache_warm`` scheduler job: it populates the
  input-hash cache for today's narrow document flag-on, is a no-op
  flag-off, misses after an input change, and a warm failure is
  recorded by the scheduler without breaking its loop.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import stat
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from conftest import make_training
from test_rust_corpus import build_synthetic_store

from strength_coach import settings_profile
from strength_coach.features import deload as deload_feature
from strength_coach.features import programme
from strength_coach.prescribe import rust_daemon, rust_export
from strength_coach.scheduling import jobs as scheduling_jobs
from strength_coach.scheduling import store as job_store
from strength_coach.scheduling.worker import drain_jobs_once
from strength_coach.store import db, importer, repositories

ROOT = Path(__file__).resolve().parents[1]
RUST_CLI = ROOT / "rust" / "target" / "release" / "resolver-cli"
REQUIRE_CLI = (
    os.environ.get("REQUIRE_RUST_CLI") == "1" or os.environ.get("CI") == "true"
)
requires_cli = pytest.mark.skipif(
    not RUST_CLI.exists() and not REQUIRE_CLI,
    reason="release resolver-cli not built (cargo build --release in rust/)",
)

ROWS = [
    {"Date": "2024-01-01", "Exercise": "Trap Bar Deadlift", "Weight_Used": "180",
     "RIR": "2", "Reps_Done": "3"},
]


@contextmanager
def store_with():
    training = make_training(ROWS)
    store = db.Store(":memory:")
    try:
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        repositories.append_athlete_profile(
            store.connection,
            effective_from="2024-01-01",
            block_start_date="2024-01-01",
        )
        yield store
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Fake daemon binaries
# ---------------------------------------------------------------------------

_FAKE_DAEMON = '''
import json, os, sys, time

MODE = {mode!r}
STATE = {state!r}
SCHEMA = {schema!r}

def bump(key):
    counts = {{}}
    if os.path.exists(STATE):
        counts = json.load(open(STATE))
    counts[key] = counts.get(key, 0) + 1
    json.dump(counts, open(STATE, "w"))
    return counts[key]

spawns = bump("spawns")
for line in sys.stdin:
    if not line.strip():
        continue
    request = json.loads(line)
    if request["op"] == "hello":
        print(json.dumps({{"id": request["id"], "ok": True, "result": {{
            "protocol": 1, "schema_version": SCHEMA,
            "operations": ["deload"]}}}}), flush=True)
        continue
    requests = bump("requests")
    if MODE == "crash_always":
        sys.exit(3)
    if MODE == "crash_once" and spawns == 1:
        sys.exit(3)
    if MODE == "hang":
        time.sleep(30)
    if MODE == "reject":
        print(json.dumps({{"id": request["id"], "ok": False, "error": {{
            "code": "invalid_input", "message": "bad document"}}}}),
            flush=True)
        continue
    print(json.dumps({{"id": request["id"], "ok": True, "result": {{
        "applied": None, "suggestion": None, "scheduled": None,
        "evaluation": {{"status": "not_activated", "failures": []}},
        "echo_date": request["document"].get("date")}}}}), flush=True)
'''


def _fake_daemon(tmp_path: Path, mode: str = "ok", schema: int | None = None):
    state = tmp_path / "state.json"
    script = tmp_path / "fake-resolver-cli"
    script.write_text(
        "#!/usr/bin/env python3\n"
        + _FAKE_DAEMON.format(
            mode=mode,
            state=str(state),
            schema=rust_export.SCHEMA_VERSION if schema is None else schema,
        )
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return str(script), state


def _counts(state: Path) -> dict[str, int]:
    return json.loads(state.read_text()) if state.exists() else {}


def _document(date: str = "2024-02-05") -> dict[str, Any]:
    return {"schema_version": rust_export.SCHEMA_VERSION, "date": date}


def test_daemon_handshake_and_derive(tmp_path) -> None:
    cli, state = _fake_daemon(tmp_path)
    manager = rust_daemon._Manager()
    try:
        result = manager.derive(cli, 5, _document())
        assert result["evaluation"]["status"] == "not_activated"
        assert _counts(state) == {"spawns": 1, "requests": 1}
        # Warm process: a second, different document reuses it.
        manager.derive(cli, 5, _document("2024-02-06"))
        assert _counts(state) == {"spawns": 1, "requests": 2}
    finally:
        manager.shutdown()


def test_daemon_cache_hit_and_invalidation(tmp_path) -> None:
    cli, state = _fake_daemon(tmp_path)
    manager = rust_daemon._Manager()
    try:
        first = manager.derive(cli, 5, _document())
        again = manager.derive(cli, 5, _document())
        assert again is first
        # Byte-identical input: no second derivation reaches the daemon.
        assert _counts(state)["requests"] == 1
        # Any input change is a different key: automatic invalidation.
        manager.derive(cli, 5, _document("2024-02-06"))
        assert _counts(state)["requests"] == 2
    finally:
        manager.shutdown()


def test_daemon_crash_restarts_once(tmp_path) -> None:
    cli, state = _fake_daemon(tmp_path, mode="crash_once")
    manager = rust_daemon._Manager()
    try:
        result = manager.derive(cli, 5, _document())
        assert result["evaluation"]["status"] == "not_activated"
        assert _counts(state)["spawns"] == 2
    finally:
        manager.shutdown()


def test_daemon_second_crash_fails_clear(tmp_path) -> None:
    cli, state = _fake_daemon(tmp_path, mode="crash_always")
    manager = rust_daemon._Manager()
    try:
        with pytest.raises(rust_daemon.RustDaemonError, match="failed twice"):
            manager.derive(cli, 5, _document())
        assert _counts(state)["spawns"] == 2
    finally:
        manager.shutdown()


def test_daemon_timeout_restarts_once_then_fails_clear(tmp_path) -> None:
    cli, state = _fake_daemon(tmp_path, mode="hang")
    manager = rust_daemon._Manager()
    try:
        with pytest.raises(rust_daemon.RustDaemonError, match="failed twice"):
            manager.derive(cli, 0.2, _document())
        assert _counts(state)["spawns"] == 2
    finally:
        manager.shutdown()


def test_daemon_stale_schema_fails_clear_without_restart(tmp_path) -> None:
    cli, state = _fake_daemon(
        tmp_path, schema=rust_export.SCHEMA_VERSION - 1
    )
    manager = rust_daemon._Manager()
    try:
        with pytest.raises(rust_daemon.RustDaemonError, match="stale"):
            manager.derive(cli, 5, _document())
        # Respawning the same binary cannot change its answer.
        assert _counts(state)["spawns"] == 1
        assert "requests" not in _counts(state)
    finally:
        manager.shutdown()


def test_daemon_missing_binary_fails_clear(tmp_path) -> None:
    manager = rust_daemon._Manager()
    try:
        with pytest.raises(rust_daemon.RustDaemonError, match="not found"):
            manager.derive(str(tmp_path / "nope"), 5, _document())
    finally:
        manager.shutdown()


def test_daemon_core_rejection_fails_clear_without_restart(tmp_path) -> None:
    cli, state = _fake_daemon(tmp_path, mode="reject")
    manager = rust_daemon._Manager()
    try:
        with pytest.raises(rust_daemon.RustDaemonError, match="bad document"):
            manager.derive(cli, 5, _document())
        assert _counts(state) == {"spawns": 1, "requests": 1}
    finally:
        manager.shutdown()


# ---------------------------------------------------------------------------
# Adapter + header wiring
# ---------------------------------------------------------------------------


def _scheduled_facts(owner_decision=None):
    return {
        "trigger": "scheduled",
        "block_week": 6,
        "applied": False,
        "evidence": {
            "kind": "scheduled",
            "event_id": "scheduled:2024-01-01:2024-02-05",
            "schedule_anchor": "2024-01-01",
            "window_starts_on": "2024-02-05",
            "window_ends_on": "2024-02-11",
            "block_week": 6,
            "every_weeks": 6,
            "postponed_until": None,
            "postponed_window_reached": False,
            "deferred_pending": False,
            "owner_decision": owner_decision,
            "owner_decision_id": 7 if owner_decision else None,
            "owner_decided_on": "2024-02-05" if owner_decision else None,
            "owner_reconsider_after": None,
        },
        "event_id": "scheduled:2024-01-01:2024-02-05",
        "schedule_anchor": "2024-01-01",
        "window_starts_on": "2024-02-05",
        "window_ends_on": "2024-02-11",
        "owner_decision": owner_decision,
        "owner_decision_id": 7 if owner_decision else None,
        "owner_decided_on": "2024-02-05" if owner_decision else None,
        "owner_reconsider_after": None,
    }


def test_deload_preview_composes_copy_from_core_facts(monkeypatch) -> None:
    payload = {
        "applied": None,
        "suggestion": _scheduled_facts(),
        "scheduled": _scheduled_facts(),
        "evaluation": {
            "status": "not_activated",
            "trigger": None,
            "failures": [],
            "spinal": None,
            "local": None,
            "scheduled": {"status": "due"},
        },
    }
    seen: dict[str, Any] = {}

    def build_deload_document(conn, *, for_date, context):
        seen.update(for_date=for_date, presentation=context.presentation)
        return {"schema_version": rust_export.SCHEMA_VERSION, "date": for_date}

    monkeypatch.setattr(rust_export, "build_deload_document", build_deload_document)
    monkeypatch.setattr(
        rust_daemon._MANAGER, "derive", lambda cli, timeout, doc: payload
    )
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.cli_path": "/bin/resolver-cli"},
            effective_from="2000-01-01",
        )
        preview = rust_daemon.deload_preview(store.connection, "2024-02-05")
    assert seen == {"for_date": "2024-02-05", "presentation": "issuance"}
    assert preview.applied is None
    assert preview.scheduled is not None
    assert preview.scheduled.reason == (
        "scheduled deload (block week 6; every 6 weeks)"
    )
    assert preview.scheduled.window_starts_on == "2024-02-05"
    assert preview.evaluation["status"] == "not_activated"
    assert preview.evaluation["failures"] == []


def _preview(owner_decision=None):
    scheduled = deload_feature.suggestion_decision_from_outcome(
        _scheduled_facts(owner_decision)
    )
    return rust_daemon.DeloadPreview(
        applied=None,
        suggestion=scheduled if owner_decision is None else None,
        scheduled=scheduled,
        evaluation={"status": "not_activated", "failures": []},
    )


def test_header_flag_on_uses_daemon_preview(monkeypatch) -> None:
    def forbidden(*_args, **_kwargs):
        raise AssertionError("python deload helpers must not run flag-on")

    monkeypatch.setattr(deload_feature, "reactive_decision", forbidden)
    monkeypatch.setattr(deload_feature, "scheduled_decision", forbidden)
    monkeypatch.setattr(rust_daemon, "deload_preview", lambda conn, date: _preview())
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        header = programme.header(store.connection, "2024-02-05")
    assert header["deload"]["status"] == "suggested"
    assert header["deload"]["scheduled"]["pending"] is True
    assert header["deload"]["scheduled"]["window_starts_on"] == "2024-02-05"
    assert header["deload"]["evaluation"]["status"] == "not_activated"


def test_header_flag_on_dismissed_event_stays_visible(monkeypatch) -> None:
    monkeypatch.setattr(
        rust_daemon, "deload_preview",
        lambda conn, date: _preview(owner_decision="dismissed"),
    )
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        header = programme.header(store.connection, "2024-02-05")
    assert header["deload"]["status"] == "none"
    assert header["deload"]["decision"] == "dismissed"
    assert header["deload"]["scheduled"]["decision_id"] == 7
    assert header["deload"]["scheduled"]["pending"] is False


def test_header_flag_on_missing_binary_fails_clear(monkeypatch) -> None:
    def missing(conn, date):
        raise rust_daemon.RustDaemonError("resolver CLI not found")

    monkeypatch.setattr(rust_daemon, "deload_preview", missing)
    with store_with() as store:
        settings_profile.save(
            store.connection,
            set_values={"rust_resolver.enabled": True},
            effective_from="2000-01-01",
        )
        with pytest.raises(rust_daemon.RustDaemonError):
            programme.header(store.connection, "2024-02-05")


def test_header_flag_off_never_touches_daemon(monkeypatch) -> None:
    def forbidden(conn, date):
        raise AssertionError("daemon preview must not run flag-off")

    monkeypatch.setattr(rust_daemon, "deload_preview", forbidden)
    with store_with() as store:
        header = programme.header(store.connection, "2024-01-15")
    assert header["deload"]["status"] == "none"


# ---------------------------------------------------------------------------
# 01:30 deload cache warm (scheduler job)
# ---------------------------------------------------------------------------

# 01:30 Europe/London on 2024-02-05 (GMT, so 01:30 UTC).
WARM_NOW = dt.datetime(2024, 2, 5, 1, 30, tzinfo=dt.UTC)


def test_cache_warm_flag_off_is_a_noop(monkeypatch) -> None:
    def forbidden(conn, date):
        raise AssertionError("daemon preview must not run flag-off")

    monkeypatch.setattr(rust_daemon, "deload_preview", forbidden)
    with store_with() as store:
        outcome = scheduling_jobs.run_deload_cache_warm(store.connection, WARM_NOW)
    assert outcome.detail == "date=2024-02-05 skipped: rust resolver disabled"
    assert outcome.follow_up_at is None


def test_cache_warm_populates_cache_and_changed_input_misses(tmp_path) -> None:
    cli, state = _fake_daemon(tmp_path)
    rust_daemon.shutdown_daemon()
    try:
        with store_with() as store:
            conn = store.connection
            settings_profile.save(
                conn,
                set_values={
                    "rust_resolver.enabled": True,
                    "rust_resolver.cli_path": cli,
                },
                effective_from="2000-01-01",
            )
            outcome = scheduling_jobs.run_deload_cache_warm(conn, WARM_NOW)
            assert outcome.detail == "date=2024-02-05 warmed status=not_activated"
            assert _counts(state) == {"spawns": 1, "requests": 1}
            # The header's identical document is now a cache hit: the
            # warm populated the cache for exactly this input hash.
            preview = rust_daemon.deload_preview(conn, "2024-02-05")
            assert preview.evaluation["status"] == "not_activated"
            assert _counts(state)["requests"] == 1
            # A profile change changes the narrow document (block
            # anchor), so the warmed entry must not be served: the
            # next derivation misses and reaches the daemon again.
            repositories.append_athlete_profile(
                conn,
                effective_from="2024-02-01",
                block_start_date="2024-01-08",
            )
            scheduling_jobs.run_deload_cache_warm(conn, WARM_NOW)
            assert _counts(state)["requests"] == 2
            # A date change likewise misses.
            scheduling_jobs.run_deload_cache_warm(
                conn, WARM_NOW + dt.timedelta(days=1)
            )
            assert _counts(state)["requests"] == 3
    finally:
        rust_daemon.shutdown_daemon()


def test_cache_warm_failure_fails_clear_without_breaking_scheduler(
    tmp_path,
) -> None:
    path = tmp_path / "coach.db"
    with db.Store(path) as store:
        settings_profile.save(
            store.connection,
            set_values={
                "rust_resolver.enabled": True,
                "rust_resolver.cli_path": str(tmp_path / "nope"),
            },
            effective_from="2000-01-01",
        )
    rust_daemon.shutdown_daemon()
    try:
        warm_spec = scheduling_jobs.JOB_SPECS[job_store.JOB_DELOAD_CACHE_WARM]
        # The seeded row has no calendar, so the first drain catches
        # the warm up immediately; the missing binary fails clear and
        # the worker records backoff instead of dying or falling back.
        assert drain_jobs_once(
            path, threading.Semaphore(1),
            specs={warm_spec.key: warm_spec}, now=WARM_NOW,
        ) is True
        with db.Store(path) as store:
            row = dict(store.connection.execute(
                "SELECT * FROM scheduled_job WHERE job_key = ?",
                (job_store.JOB_DELOAD_CACHE_WARM,),
            ).fetchone())
        assert row["attempt_count"] == 1
        assert row["quarantine"] == 0
        assert "not found" in row["last_error"]
        assert row["retry_at"] is not None
        assert row["last_success_at"] is None
        # The loop is unbroken: another due job still runs at the
        # same instant (the warm's retry gate applies only to itself).
        ran = []
        other = scheduling_jobs.JobSpec(
            job_store.JOB_PLAN_PREGENERATION,
            lambda conn, now: ran.append(now) or scheduling_jobs.JobOutcome(
                detail="ok"
            ),
            scheduling_jobs.next_pregen_calendar,
            uses_cpu_slot=False,
        )
        assert drain_jobs_once(
            path, threading.Semaphore(1),
            specs={warm_spec.key: warm_spec, other.key: other}, now=WARM_NOW,
        ) is True
        assert ran == [WARM_NOW]
    finally:
        rust_daemon.shutdown_daemon()


# ---------------------------------------------------------------------------
# Narrow vs full equivalence on the synthetic corpus (real binary)
# ---------------------------------------------------------------------------


def _narrow_projection_of_full(full: dict[str, Any]) -> dict[str, Any]:
    """The narrow document a full document's facts project to.

    Test-side mirror of the field selection: every row the full
    document carries, slimmed to the narrow shapes. The exporter's
    bounded narrow document must derive identically to this
    unbounded projection — that is what proves the bound drops
    nothing the derivation reads.
    """
    return {
        "schema_version": full["schema_version"],
        "date": full["session"]["date"],
        "block_start_date": full["calendar"]["block_start_date"],
        "deload": full["deload"],
        "symptom_rows": [
            {k: v for k, v in row.items() if k != "recorded_on"}
            for row in full["safety"]["symptom_rows"]
        ],
        "injury_regions": [
            {
                k: v
                for k, v in region.items()
                if k not in ("signal_enabled", "irritants")
            }
            for region in full["safety"]["injury_regions"]
        ],
        "load_weights": full["safety"]["load_weights"],
        "working_sets": [
            {
                "session_id": row["session_id"],
                "exercise_id": row["exercise_id"],
                "date": row["date"],
                "load_kg": row["load_kg"],
                "reps": row["reps"],
                "rir": row["rir"],
            }
            for row in full["history"]["continuity_sets"]
            if row["is_working_set"]
        ],
        "e1rm_applicable": full["history"]["e1rm_applicable"],
        "e1rm_max_usable_reps": full["history"]["e1rm_policy"][
            "max_usable_reps"
        ],
        "exercise_projection": {
            exercise_id: {
                k: v for k, v in entry.items() if k != "volume_target_key"
            }
            for exercise_id, entry in full["volume"][
                "exercise_projection"
            ].items()
        },
        "spinal": {
            "cap": full["constraints"]["spinal"]["cap"],
            "set_factors": full["constraints"]["spinal"]["set_factors"],
            "intensity_factors": full["constraints"]["spinal"][
                "intensity_factors"
            ],
            "costs": full["volume"]["policy"]["spinal"]["costs"],
            "excluded_patterns": full["volume"]["policy"]["spinal"][
                "excluded_patterns"
            ],
        },
    }


@requires_cli
def test_narrow_document_matches_full_document_on_corpus() -> None:
    store = build_synthetic_store(sessions=36)
    try:
        conn = store.connection
        # A block anchor and symptom evidence, so the scheduled
        # and local derivations have something to judge; the
        # corpus history exercises the spinal trigger's weeks.
        repositories.append_athlete_profile(
            conn,
            effective_from="2026-01-01",
            block_start_date="2026-02-02",
            max_session_minutes=180,
        )
        for logged_on, region, level in [
            ("2026-02-02", "knee", 2),
            ("2026-02-05", "knee", 3),
            ("2026-03-16", "low_back", 2),
            ("2026-03-19", "low_back", 2),
            ("2026-05-04", "shoulder", 0),
        ]:
            conn.execute(
                "INSERT INTO symptom_log "
                "(logged_on, timing, region, level, created_at) "
                "VALUES (?, 'post_session', ?, ?, ?)",
                (logged_on, region, level, f"{logged_on}T20:00:00"),
            )
        conn.commit()
        manager = rust_daemon._Manager()
        try:
            for for_date in (
                "2026-02-09",
                "2026-03-16",
                "2026-03-23",
                "2026-05-11",
                "2026-09-07",
            ):
                for presentation in ("issuance", "preview", "forecast"):
                    context = deload_feature.DeloadContext(
                        presentation=presentation
                    )
                    narrow = rust_export.build_deload_document(
                        conn, for_date=for_date, context=context
                    )
                    full = rust_export.build_document(
                        conn,
                        for_date=for_date,
                        session_type="squat",
                        deload_context=context,
                    )
                    # The narrow document is the smaller export by
                    # construction: no pools, no other history.
                    assert len(json.dumps(narrow)) < len(json.dumps(full))
                    from_narrow = manager.derive(str(RUST_CLI), 30, narrow)
                    from_full = manager.derive(
                        str(RUST_CLI), 30, _narrow_projection_of_full(full)
                    )
                    assert from_narrow == from_full, (
                        for_date,
                        presentation,
                    )
        finally:
            manager.shutdown()
    finally:
        store.close()

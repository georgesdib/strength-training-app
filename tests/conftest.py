"""Shared fixtures.

Tests fall into two groups:

* pure unit tests that build tiny frames in memory (fast, no repo data);
* `integration` tests that read the real CSVs in `data/raw`. Those are allowed to
  be slow but must stay deterministic — they assert measured facts recorded in
  docs/EVIDENCE.md, so a silent change in cleaning shows up as a test failure.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _disk_backed_pytest_tmp() -> Path | None:
    """Disk-backed scratch root when /tmp is a tmpfs, else None.

    The external disk is exFAT (fixed modes like 0755/0644), so it cannot host tests that
    assert POSIX permissions; the root filesystem's cache dir is a real POSIX filesystem.
    """
    try:
        mounts = [line.split() for line in Path("/proc/mounts").read_text().splitlines()]
    except OSError:
        return None
    if not any(len(parts) >= 3 and parts[1] == "/tmp" and parts[2] == "tmpfs" for parts in mounts):
        return None
    cache = Path(os.environ.get("XDG_CACHE_HOME", str(Path.home() / ".cache")))
    root = cache / "pytest-tmp"
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
    except OSError:
        return None
    return root if os.access(root, os.W_OK) else None


@contextlib.contextmanager
def serving(httpd):
    """Run an HTTP server on a thread for the block, then shut it down.

    `shutdown()` waits for the serve loop's next poll. At the default 0.5 s that was about
    half a second of idle teardown in every server test.
    """
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
    )
    thread.start()
    try:
        yield
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


@contextlib.contextmanager
def stopping_dispatcher():
    """Stop the per-process iOS plan dispatcher, so the next test does not inherit one
    watching a temporary database that has been deleted.

    List it before `serving`, so the server stops first.
    """
    from strength_coach.web import ios_plan_worker

    try:
        yield
    finally:
        ios_plan_worker.stop_dispatcher()


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    """Keep pytest scratch off this box's 1.9G /tmp tmpfs when it is RAM-backed.

    Agent shells run `bash -c` and never read ~/.bashrc, so the shell-level PYTEST_ADDOPTS
    workaround cannot be relied on here (it filled /tmp on 2026-12-19). Redirecting the temp
    root keeps pytest's normal numbered-directory retention; an explicit TMPDIR still wins.
    On machines whose /tmp is a normal disk filesystem the default is unchanged.
    """
    if os.environ.get("TMPDIR"):
        return
    root = _disk_backed_pytest_tmp()
    if root is None:
        return
    os.environ["TMPDIR"] = str(root)
    tempfile.tempdir = None


@pytest.fixture(scope="session", autouse=True)
def fast_test_migrations():
    """Apply the migrated schema from a snapshot instead of replaying 46 migrations.

    Every test worker pays the full migration cost once; each test database then loads the
    serialized snapshot. Tests that pass an explicit migrations directory still run the real
    migrator, so migration-order/checksum coverage is preserved.
    """
    from strength_coach.store import db

    original = db.migrate
    template = sqlite3.connect(":memory:")
    template.row_factory = sqlite3.Row
    original(template)
    snapshot = template.serialize()
    versions = [migration.version for migration in db.discover_migrations()]
    template.close()
    # A fresh in-memory source per backup target. `deserialize` on a file connection only
    # fills that connection's page cache, so `backup` is what actually writes the file.
    source = sqlite3.connect(":memory:")
    source.row_factory = sqlite3.Row
    source.deserialize(snapshot)

    def migrate(conn, migrations_dir=None):
        if migrations_dir is None and not db.applied_migrations(conn):
            source.backup(conn)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA synchronous = OFF")  # disposable test DB; durability pinned via real migrator
            return versions
        return original(conn, migrations_dir)

    db.migrate = migrate
    try:
        yield
    finally:
        db.migrate = original
        source.close()


@pytest.fixture(autouse=True)
def no_background_doc_refresh(monkeypatch):
    """Keep UI saves in tests from rewriting the checkout's generated docs.

    A save starts a thread that regenerates the real files half a second later, by which
    time another test may have swapped in a fake input. That rewrote
    `EXERCISE-DEMANDS.md` and failed the catalogue tests running beside it. A test that
    checks a save schedules the refresh replaces this with its own recorder.
    """
    from strength_coach.web import server

    monkeypatch.setattr(server, "_schedule_generated_doc_refresh", lambda: None)


@pytest.fixture(autouse=True)
def default_profile_session_target(monkeypatch):
    """Keep unrelated tests independent of the now-required session-time target.

    A test that appends a profile without specifying max_session_minutes still gets the
    required value. The dedicated missing-target tests use the real function via the
    real_session_target marker.
    """
    from strength_coach.store import repositories

    original = repositories.append_athlete_profile

    def with_default(*args, **kwargs):
        if kwargs.get("max_session_minutes") is None:
            kwargs["max_session_minutes"] = 120
        return original(*args, **kwargs)

    monkeypatch.setattr(repositories, "append_athlete_profile", with_default)


@pytest.fixture(autouse=True)
def default_session_target(monkeypatch, request):
    """Give tests without a profile a target; the real guard has explicit tests."""
    if request.node.get_closest_marker("real_session_target"):
        return
    from strength_coach.prescribe import time_fit

    real = time_fit.required_target
    real_from_store = time_fit.required_target_from_store

    def with_default(conn, for_date):
        try:
            return real(conn, for_date)
        except time_fit.SessionTargetRequired:
            return 120

    def with_default_from_store(store, for_date):
        try:
            return real_from_store(store, for_date)
        except time_fit.SessionTargetRequired:
            return 120

    # Both entry points: the build reads through the view, and a test that calls the
    # conn-facing adapter directly must see the same default.
    monkeypatch.setattr(time_fit, "required_target", with_default)
    monkeypatch.setattr(time_fit, "required_target_from_store", with_default_from_store)


@pytest.fixture(autouse=True)
def python_paths(request, monkeypatch):
    """Tests run as the app ships: resolver on, prescribing in the Rust core.

    A test of the Python paths that remain behind `rust_resolver.enabled: false`
    (issue #156) says so with ``@pytest.mark.python_paths``, which turns the Rust
    resolver off and uses the fixed-template build (`resolver.enabled: false`) those
    tests pin.
    """
    if not request.node.get_closest_marker("python_paths"):
        yield
        return

    from strength_coach import core_config

    original = core_config.read_documents

    def python_defaults(paths):
        documents = original(paths)
        defaults = {
            **documents["settings_defaults"]["defaults"],
            "rust_resolver.enabled": False,
            "resolver.enabled": False,
        }
        return {
            **documents,
            "settings_defaults": {**documents["settings_defaults"], "defaults": defaults},
        }

    monkeypatch.setattr(core_config, "read_documents", python_defaults)
    core_config.clear_cache()
    try:
        yield
    finally:
        core_config.clear_cache()


@pytest.fixture(autouse=True)
def pinned_entropy_seed(monkeypatch):
    """Pin the entropy seed source so resolver builds are deterministic.

    Production draws fresh entropy per first prescribe on both resolver
    paths (issue #113 stage 3) and stores the seed in the snapshot; tests
    pin the entropy *source* to 42 instead of pinning every build, so
    seed-source labels, stored-seed reuse and override precedence still
    exercise the real resolution. Tests that assert entropy itself use
    the real ``resolve_seed`` with an explicit override/stored seed.
    """
    from strength_coach.prescribe import seed as seed_mod

    monkeypatch.setattr(seed_mod, "_entropy_seed", lambda: 42)


@pytest.fixture(autouse=True)
def clear_prescription_result_cache():
    """Keep the in-process result cache from carrying one test's build into another."""
    from strength_coach.prescribe import engine

    engine.clear_prescription_cache()
    yield
    engine.clear_prescription_cache()


@pytest.fixture(scope="session")
def repo_root() -> Path:
    return REPO_ROOT


@pytest.fixture(scope="session")
def data_available() -> bool:
    from strength_coach.utils import paths

    return paths.training_log_csv().exists()


@pytest.fixture(scope="session")
def training_frame(data_available):
    """Real training log, raw strings, untouched by cleaning."""
    if not data_available:
        pytest.skip("raw CSVs not present")
    from strength_coach.utils import io_utils

    return io_utils.read_training_log()


@pytest.fixture(scope="session")
def readiness_frame(data_available):
    if not data_available:
        pytest.skip("raw CSVs not present")
    from strength_coach.utils import io_utils

    return io_utils.read_readiness()


@pytest.fixture(scope="session")
def populated_db(tmp_path_factory, training_frame, readiness_frame):
    """One real import shared by every integration test that needs stored rows.

    Importing the full export takes ~30s, so doing it once keeps the suite honest rather than
    tempting anyone to drop the integration coverage.
    """
    from strength_coach.store import db, importer
    from strength_coach.utils import paths

    path = tmp_path_factory.mktemp("store") / "coach.db"
    store = db.Store(path)
    shas = (importer.sha256_file(paths.training_log_csv()),)
    report = importer.import_export(
        store.connection,
        training_frame,
        training_sha256=shas[0],
    )
    yield store, report, shas
    store.close()


def make_training(rows: list[dict]):
    """Build a raw-shaped training frame from partial rows.

    Only the fields a test cares about need to be supplied; the rest default to the export's
    own "not recorded" representation, so fixtures stay readable.
    """
    import pandas as pd

    defaults = {
        "Date": "2024-01-01",
        "Workout": "Sheiko",
        "Exercise": "Competition Squat",
        "Weight_Used": "100.0",
        "Weight_Units": "kg",
        "Reps_Done": "5",
        "RIR": "2",
        "ExertionLoad": "0.0",
        "Main_Muscle": "Quadriceps",
        "Mechanics": "Compound",
        "Force": "Push",
        "Avg_velocity": "0.000000",
        "Avg_power": "0",
        "Avg_rom": "0",
        "TUT": "0",
        "Form": "0",
        "Video": "",
    }
    merged = [{**defaults, **row} for row in rows]
    return pd.DataFrame(merged, dtype="str" if hasattr(pd, "StringDtype") else None).astype(str)

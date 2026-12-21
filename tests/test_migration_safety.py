"""Migration safety: atomic application, pre-migration snapshot, newer-DB refusal.

These tests use an explicit migrations directory against a real file database with
existing rows, so they exercise the real migrator rather than the conftest snapshot.
"""

from __future__ import annotations

import sqlite3

import pytest

from strength_coach.store import db


def _write_migrations(directory, scripts: dict[str, str]):
    directory.mkdir(parents=True, exist_ok=True)
    for name, sql in scripts.items():
        (directory / name).write_text(sql, encoding="utf-8")
    return directory


def _snapshots(tmp_path):
    return sorted(tmp_path.glob("*.pre-migration-*.db"))


def test_failed_migration_rolls_back_and_leaves_snapshot(tmp_path):
    migrations = _write_migrations(tmp_path / "migrations", {
        "0001_first.sql": "CREATE TABLE thing (id INTEGER PRIMARY KEY, note TEXT);",
    })
    path = tmp_path / "coach.db"
    conn = db.connect(path)
    try:
        assert db.migrate(conn, migrations) == ["0001"]
        conn.execute("INSERT INTO thing (id, note) VALUES (1, 'keep me')")
        # A fresh database has no history to protect: no snapshot for 0001.
        assert _snapshots(tmp_path) == []

        # Second migration fails halfway through, after a destructive statement.
        _write_migrations(migrations, {
            "0002_broken.sql": (
                "UPDATE thing SET note = 'clobbered';\n"
                "CREATE TABLE extra (id INTEGER);\n"
                "INSERT INTO missing_table VALUES (1);\n"
            ),
        })
        with pytest.raises(db.MigrationError, match="failed to apply 0002_broken.sql"):
            db.migrate(conn, migrations)

        # Nothing from 0002 survived: data intact, no new table, no version row.
        assert conn.execute("SELECT note FROM thing WHERE id = 1").fetchone()[0] == "keep me"
        assert conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'extra'"
        ).fetchone() is None
        assert set(db.applied_migrations(conn)) == {"0001"}

        # The pre-migration snapshot exists and holds the pre-0002 state.
        snapshots = _snapshots(tmp_path)
        assert len(snapshots) == 1
        restored = sqlite3.connect(str(snapshots[0]))
        try:
            assert restored.execute(
                "SELECT note FROM thing WHERE id = 1").fetchone()[0] == "keep me"
            assert restored.execute(
                "SELECT version FROM schema_migration").fetchall() == [("0001",)]
        finally:
            restored.close()
    finally:
        conn.close()


def test_snapshot_only_when_migrations_pending(tmp_path):
    migrations = _write_migrations(tmp_path / "migrations", {
        "0001_first.sql": "CREATE TABLE thing (id INTEGER PRIMARY KEY);",
        "0002_second.sql": "CREATE TABLE other (id INTEGER PRIMARY KEY);",
    })
    conn = db.connect(tmp_path / "coach.db")
    try:
        assert db.migrate(conn, migrations) == ["0001", "0002"]
        # Fresh database: applying everything at once takes no snapshot.
        assert _snapshots(tmp_path) == []
        # Re-running with nothing pending takes none either.
        assert db.migrate(conn, migrations) == []
        assert _snapshots(tmp_path) == []

        _write_migrations(migrations, {
            "0003_third.sql": "CREATE TABLE third (id INTEGER PRIMARY KEY);",
        })
        assert db.migrate(conn, migrations) == ["0003"]
        snapshots = _snapshots(tmp_path)
        assert len(snapshots) == 1
        assert "pre-migration-0003-" in snapshots[0].name
    finally:
        conn.close()


def test_newer_database_is_refused(tmp_path):
    migrations = _write_migrations(tmp_path / "migrations", {
        "0001_first.sql": "CREATE TABLE thing (id INTEGER PRIMARY KEY);",
    })
    path = tmp_path / "coach.db"
    conn = db.connect(path)
    try:
        assert db.migrate(conn, migrations) == ["0001"]
        # Simulate a database migrated by newer code.
        conn.execute(
            "INSERT INTO schema_migration (version, checksum) VALUES ('9999', 'abc')")
        with pytest.raises(db.MigrationError, match="newer than the running code"):
            db.migrate(conn, migrations)
        # Refusal happens before any snapshot or change.
        assert _snapshots(tmp_path) == []
    finally:
        conn.close()

    # Store() surfaces the same refusal instead of opening the database.
    with pytest.raises(db.MigrationError, match="unknown to this code"):
        db.Store(path)

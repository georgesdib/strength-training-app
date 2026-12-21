from __future__ import annotations

import stat

from strength_coach.store import db


def test_file_database_uses_full_sync_wal_and_private_permissions(tmp_path):
    path = tmp_path / "coach.db"
    conn = db.connect(path)
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert conn.execute("PRAGMA wal_autocheckpoint").fetchone()[0] == 1000
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    finally:
        conn.close()


def test_store_close_runs_nonblocking_wal_checkpoint(tmp_path, monkeypatch):
    path = tmp_path / "coach.db"
    store = db.Store(path)
    statements = []
    store.connection.set_trace_callback(statements.append)
    store.close()
    assert any("wal_checkpoint(PASSIVE)" in sql for sql in statements)


def test_scheduled_maintenance_checks_integrity_and_checkpoints(tmp_path):
    path = tmp_path / "coach.db"
    conn = db.connect(path)
    try:
        result = db.maintain(conn)
        assert result["integrity"] == "ok"
        assert result["checkpoint"] is not None
    finally:
        conn.close()

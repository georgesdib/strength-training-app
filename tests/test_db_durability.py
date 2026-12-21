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
    calls = []
    original = store.connection.execute

    def recording_execute(sql, *args):
        if "wal_checkpoint(PASSIVE)" in sql:
            calls.append(sql)
        return original(sql, *args)

    monkeypatch.setattr(store.connection, "execute", recording_execute)
    store.close()
    assert calls == ["PRAGMA wal_checkpoint(PASSIVE)"]

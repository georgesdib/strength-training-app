"""Web database save/restore: private export, strict preflight, resume and rollback."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sqlite3
import subprocess
import tarfile
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from conftest import make_training

from strength_coach.store import db, importer
from strength_coach.web import database_transfer
from strength_coach.web import server as web_server
from strength_coach.web.server import create_server
from tools import db_transfer

ROWS = [
    {"Date": "2024-02-02", "Exercise": "Safety Squat Bar", "Weight_Used": "100",
     "RIR": "2", "Reps_Done": "5"},
    {"Date": "2024-02-02", "Exercise": "Competition Bench Press", "Weight_Used": "80",
     "RIR": "2", "Reps_Done": "5"},
]
TARGET_ROWS = [
    {"Date": "2023-03-03", "Exercise": "Safety Squat Bar", "Weight_Used": "90",
     "RIR": "2", "Reps_Done": "5"},
]


def _seed(path: Path, rows: list[dict], marker: str) -> None:
    with db.Store(path) as store:
        training = make_training(rows)
        importer.import_export(
            store.connection, training,
            training_sha256=importer.sha256_frame(training),
        )
        store.connection.execute("CREATE TABLE IF NOT EXISTS probe (value TEXT)")
        store.connection.execute("DELETE FROM probe")
        store.connection.execute("INSERT INTO probe (value) VALUES (?)", (marker,))


def _probe(path: Path) -> str:
    with contextlib.closing(sqlite3.connect(path)) as conn:
        return str(conn.execute("SELECT value FROM probe").fetchone()[0])


def _export(source: Path, archive: Path) -> db_transfer.ExportResult:
    return db_transfer.export_database(source, archive)


def _migrations_through(tmp_path: Path, version: str) -> Path:
    directory = tmp_path / f"migrations-{version}"
    directory.mkdir(exist_ok=True)
    for path in sorted(db.MIGRATIONS_DIR.glob("*.sql")):
        if path.stem.split("_", 1)[0] <= version:
            shutil.copyfile(path, directory / path.name)
    return directory


def _make_db_at(path: Path, migrations: Path | None, marker: str) -> None:
    conn = db.connect(path)
    try:
        db.migrate(conn, migrations_dir=migrations)
        conn.execute("CREATE TABLE probe (value TEXT)")
        conn.execute("INSERT INTO probe (value) VALUES (?)", (marker,))
    finally:
        conn.close()


def _tamper_archive_database(archive: Path, scratch: Path) -> None:
    extracted = scratch / "tampered"
    extracted.mkdir()
    with tarfile.open(archive, "r:gz") as source:
        for member in source.getmembers():
            handle = source.extractfile(member)
            assert handle is not None
            data = handle.read() + b"tampered" if member.name == "coach.db" else handle.read()
            target = extracted / member.name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    with tarfile.open(archive, "w:gz") as target_tar:
        for name in ("coach.db", "manifest.json"):
            target_tar.add(extracted / name, arcname=name)


class FakeController:
    """Records systemd calls and can simulate failures."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.active = {database_transfer.INTELLIGENCE_SERVICE: False}
        self.db_paths: dict[str, Path] = {}
        self.fail_restart = False
        self.fail_start = False

    def is_active(self, unit: str) -> bool:
        self.calls.append(("is_active", unit))
        return bool(self.active.get(unit, False))

    def stop(self, unit: str) -> None:
        self.calls.append(("stop", unit))
        self.active[unit] = False

    def start(self, unit: str) -> None:
        self.calls.append(("start", unit))
        if self.fail_start:
            raise database_transfer.ServiceControlError("simulated start failure")
        self.active[unit] = True

    def restart_web(self, unit: str) -> None:
        self.calls.append(("restart", unit))
        if self.fail_restart:
            raise database_transfer.ServiceControlError("simulated restart failure")

    def service_db_path(self, unit: str) -> Path | None:
        self.calls.append(("service_db_path", unit))
        return self.db_paths.get(unit)


@contextlib.contextmanager
def _running(db_path: Path):
    httpd = create_server(db_path, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def _get(base: str, path: str) -> tuple[int, bytes, dict[str, str]]:
    try:
        with urllib.request.urlopen(base + path) as response:
            return response.status, response.read(), dict(response.headers)
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, exc.read(), dict(exc.headers)
        finally:
            exc.close()


def _get_json(base: str, path: str) -> tuple[int, dict]:
    status, body, _headers = _get(base, path)
    return status, json.loads(body.decode())


def _post_json(base: str, path: str, payload: dict) -> tuple[int, dict]:
    request = urllib.request.Request(
        base + path,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "{}")
        finally:
            exc.close()


def _post_upload(base: str, data: bytes) -> tuple[int, dict]:
    request = urllib.request.Request(
        base + "/api/database/restore",
        data=data,
        headers={"Content-Type": "application/octet-stream"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(exc.read().decode() or "{}")
        finally:
            exc.close()


@pytest.fixture
def source_archive(tmp_path: Path) -> Path:
    source = tmp_path / "source.db"
    _seed(source, ROWS, "source")
    archive = tmp_path / "coach-db-source.tar.gz"
    _export(source, archive)
    return archive


@pytest.fixture
def target_db(tmp_path: Path) -> Path:
    target = tmp_path / "coach.db"
    _seed(target, TARGET_ROWS, "target")
    return target


def _stage_via_module(db_path: Path, archive: Path, controller: FakeController) -> dict:
    data = archive.read_bytes()
    result = database_transfer.receive_and_preflight_restore(
        db_path, io.BytesIO(data), len(data),
    )
    token = result["pending"]["token"]
    confirmed = database_transfer.confirm_restore(db_path, token, controller=controller)
    assert confirmed["state"] == "restarting"
    return result["pending"]


def test_export_downloads_private_db_only_archive(tmp_path: Path, monkeypatch, target_db):
    controller = FakeController()
    monkeypatch.setattr(web_server.Handler, "service_controller", controller)
    with _running(target_db) as base:
        status, payload = _post_json(base, "/api/database/export", {})
        assert status == 201
        assert payload["download_url"] == f"/api/database/exports/{payload['name']}"
        assert payload["schema_latest"] == db.discover_migrations()[-1].version
        assert "unencrypted" in payload["warning"]
        archive_path = target_db.parent / "exports" / payload["name"]
        assert archive_path.is_file()
        assert archive_path.stat().st_mode & 0o777 == 0o600
        with tarfile.open(archive_path, "r:gz") as tar:
            names = set(tar.getnames())
            assert names == {"coach.db", "manifest.json"}
            manifest = json.loads(tar.extractfile("manifest.json").read().decode())
        assert manifest["local_config"] == []
        assert manifest["format"] == db_transfer.FORMAT
        status, body, headers = _get(base, payload["download_url"])
        assert status == 200
        assert body == archive_path.read_bytes()
        assert headers["Content-Type"] == "application/gzip"
        assert headers["Content-Disposition"] == f'attachment; filename="{payload["name"]}"'
        assert headers["Cache-Control"] == "no-store"
        assert db_transfer.preflight_archive(archive_path).source.latest == payload["schema_latest"]


def test_export_download_rejects_arbitrary_paths(tmp_path: Path, monkeypatch, target_db):
    monkeypatch.setattr(web_server.Handler, "service_controller", FakeController())
    with _running(target_db) as base:
        for path in (
            "/api/database/exports/coach.db",
            "/api/database/exports/..%2Fcoach.db",
            "/api/database/exports/%2e%2e%2fdata%2fcoach.db",
        ):
            status, payload = _get_json(base, path)
            assert status == 404, path
            assert payload["code"] == "not_found"


def test_upload_preflights_and_confirm_schedules_restart(
    tmp_path: Path, monkeypatch, target_db, source_archive,
):
    controller = FakeController()
    monkeypatch.setattr(web_server.Handler, "service_controller", controller)
    with _running(target_db) as base:
        status, payload = _post_upload(base, source_archive.read_bytes())
        assert status == 200
        pending = payload["pending"]
        assert pending["state"] == "awaiting_confirmation"
        assert pending["source_latest"] == pending["code_latest"]
        assert _probe(target_db) == "target"
        paths = database_transfer.TransferPaths(target_db)
        staged = paths.staged_path(pending_archive_name(paths))
        assert staged.is_file() and staged.stat().st_mode & 0o777 == 0o600
        assert paths.pending_file.stat().st_mode & 0o777 == 0o600
        assert paths.root.stat().st_mode & 0o777 == 0o700
        status, error = _post_json(
            base, "/api/database/restore/confirm", {"token": "wrong"},
        )
        assert status == 409 and error["code"] == "invalid_restore_token"
        assert ("restart", database_transfer.WEB_SERVICE) not in controller.calls
        status, confirmed = _post_json(
            base, "/api/database/restore/confirm", {"token": pending["token"]},
        )
        assert status == 202 and confirmed["state"] == "restarting"
        assert ("restart", database_transfer.WEB_SERVICE) in controller.calls
        assert json.loads(paths.pending_file.read_text())["state"] == "scheduled"


def pending_archive_name(paths: database_transfer.TransferPaths) -> str:
    return str(json.loads(paths.pending_file.read_text())["archive_file"])


def test_restore_startup_replaces_database_and_serves_restored_history(
    tmp_path: Path, monkeypatch, target_db, source_archive,
):
    controller = FakeController()
    _stage_via_module(target_db, source_archive, controller)
    status = database_transfer.apply_pending_restore(target_db, controller=controller)
    assert status is not None and status["state"] == "success"
    assert _probe(target_db) == "source"
    backups = list(target_db.parent.glob("coach.db.pre-transfer-*"))
    assert len(backups) == 1
    assert backups[0].stat().st_mode & 0o777 == 0o600
    assert _probe(backups[0]) == "target"
    paths = database_transfer.TransferPaths(target_db)
    assert not paths.pending_file.exists()
    assert not any(paths.staging_dir.iterdir())
    monkeypatch.setattr(web_server.Handler, "service_controller", controller)
    with _running(target_db) as base:
        status_code, history = _get_json(base, "/api/history?limit=10")
        assert status_code == 200
        dates = [row["occurred_on"] for row in history["sessions"]]
        assert "2024-02-02" in dates
        assert "2023-03-03" not in dates


def _rejected_archives(tmp_path: Path, source_archive: Path) -> list[tuple[str, bytes, str, dict]]:
    cases: list[tuple[str, bytes, str, dict]] = []
    cases.append(("wrong-format", b"not a tar archive", "invalid_archive", {}))
    cases.append(("gpg", b"-----BEGIN PGP MESSAGE-----\nsecret\n", "encrypted_archive", {}))
    tampered = tmp_path / "tampered.tar.gz"
    tampered.write_bytes(source_archive.read_bytes())
    _tamper_archive_database(tampered, tmp_path)
    cases.append(("checksum", tampered.read_bytes(), "checksum_mismatch", {}))
    old_source = tmp_path / "old-source.db"
    _make_db_at(old_source, _migrations_through(tmp_path, "0050"), "old")
    old_archive = tmp_path / "old.tar.gz"
    _export(old_source, old_archive)
    cases.append(("old-schema", old_archive.read_bytes(), "schema_mismatch", {
        "archive_schema": "0050",
        "code_schema": db.discover_migrations()[-1].version,
    }))
    config_dir = tmp_path / "local-config"
    config_dir.mkdir()
    (config_dir / "llm.local.toml").write_text("model = \"secret\"\n", encoding="utf-8")
    local_source = tmp_path / "local-source.db"
    _seed(local_source, ROWS, "local")
    local_archive = tmp_path / "local.tar.gz"
    db_transfer.export_database(
        local_source, local_archive, include_local_config=True, config_dir=config_dir,
    )
    cases.append(("local-config", local_archive.read_bytes(), "local_config_not_allowed", {}))
    return cases


@pytest.mark.parametrize("case, expected_kind, expected_details", [
    ("wrong-format", "invalid_archive", {}),
    ("gpg", "encrypted_archive", {}),
    ("checksum", "checksum_mismatch", {}),
    ("old-schema", "schema_mismatch", {"has_versions": True}),
    ("local-config", "local_config_not_allowed", {}),
])
def test_upload_rejections_leave_db_and_service_untouched(
    tmp_path: Path, monkeypatch, target_db, source_archive,
    case, expected_kind, expected_details,
):
    controller = FakeController()
    monkeypatch.setattr(web_server.Handler, "service_controller", controller)
    cases = {item[0]: item for item in _rejected_archives(tmp_path, source_archive)}
    _name, data, expected_code, details = cases[case]
    assert expected_code == expected_kind
    with _running(target_db) as base:
        status, payload = _post_upload(base, data)
        assert status in (400, 409), payload
        assert payload["code"] == expected_kind
        if expected_details.get("has_versions"):
            assert payload["details"]["archive_schema"] == details["archive_schema"]
            assert payload["details"]["code_schema"] == details["code_schema"]
            assert details["archive_schema"] in payload["error"]
            assert details["code_schema"] in payload["error"]
        assert _probe(target_db) == "target"
        paths = database_transfer.TransferPaths(target_db)
        assert not paths.pending_file.exists()
        assert not paths.staging_dir.exists() or not any(paths.staging_dir.iterdir())
        assert not controller.calls or all(call[0] != "restart" for call in controller.calls)


def test_confirm_restart_failure_keeps_upload_and_reports_503(
    tmp_path: Path, monkeypatch, target_db, source_archive,
):
    controller = FakeController()
    controller.fail_restart = True
    monkeypatch.setattr(web_server.Handler, "service_controller", controller)
    with _running(target_db) as base:
        status, payload = _post_upload(base, source_archive.read_bytes())
        assert status == 200
        status, error = _post_json(
            base, "/api/database/restore/confirm", {"token": payload["pending"]["token"]},
        )
        assert status == 503
        assert error["code"] == "service_restart_failed"
        paths = database_transfer.TransferPaths(target_db)
        assert json.loads(paths.pending_file.read_text())["state"] == "awaiting_confirmation"
        assert _probe(target_db) == "target"
        status_payload = database_transfer.status_payload(target_db)
        assert status_payload["last_result"]["state"] == "failure"


def test_status_lists_pending_and_rejects_concurrent_transfers(
    tmp_path: Path, monkeypatch, target_db, source_archive,
):
    controller = FakeController()
    monkeypatch.setattr(web_server.Handler, "service_controller", controller)
    with _running(target_db) as base:
        status, payload = _post_upload(base, source_archive.read_bytes())
        assert status == 200
        status, status_payload = _get_json(base, "/api/database/status")
        assert status == 200
        assert status_payload["state"] == "awaiting_confirmation"
        assert status_payload["pending"]["token"] == payload["pending"]["token"]
        assert status_payload["code_schema"]["latest"] == payload["pending"]["code_latest"]
        status, error = _post_upload(base, source_archive.read_bytes())
        assert status == 409 and error["code"] == "transfer_in_progress"
        status, error = _post_json(base, "/api/database/export", {})
        assert status == 409 and error["code"] == "transfer_in_progress"
        status, canceled = _post_json(
            base, "/api/database/restore/cancel", {"token": payload["pending"]["token"]},
        )
        assert status == 200 and canceled["state"] == "canceled"
        paths = database_transfer.TransferPaths(target_db)
        assert not paths.pending_file.exists()
        assert _probe(target_db) == "target"
        assert json.loads(paths.status_file.read_text())["state"] == "canceled"


def test_cancel_rejects_wrong_token(tmp_path: Path, monkeypatch, target_db, source_archive):
    monkeypatch.setattr(web_server.Handler, "service_controller", FakeController())
    with _running(target_db) as base:
        status, payload = _post_upload(base, source_archive.read_bytes())
        assert status == 200
        status, error = _post_json(
            base, "/api/database/restore/cancel", {"token": "wrong"},
        )
        assert status == 409 and error["code"] == "invalid_restore_token"
        paths = database_transfer.TransferPaths(target_db)
        assert paths.pending_file.exists()
        assert payload["pending"]["token"]


def test_apply_stops_and_restarts_sharing_intelligence_service(
    tmp_path: Path, target_db, source_archive,
):
    controller = FakeController()
    controller.active[database_transfer.INTELLIGENCE_SERVICE] = True
    controller.db_paths[database_transfer.INTELLIGENCE_SERVICE] = target_db
    _stage_via_module(target_db, source_archive, controller)
    controller.calls.clear()
    status = database_transfer.apply_pending_restore(target_db, controller=controller)
    assert status is not None and status["state"] == "success"
    assert ("stop", database_transfer.INTELLIGENCE_SERVICE) in controller.calls
    assert ("start", database_transfer.INTELLIGENCE_SERVICE) in controller.calls
    assert controller.calls.index(("stop", database_transfer.INTELLIGENCE_SERVICE)) < \
        controller.calls.index(("start", database_transfer.INTELLIGENCE_SERVICE))
    assert _probe(target_db) == "source"


def test_apply_reports_intelligence_restart_failure_after_restore(
    tmp_path: Path, target_db, source_archive,
):
    controller = FakeController()
    controller.active[database_transfer.INTELLIGENCE_SERVICE] = True
    controller.db_paths[database_transfer.INTELLIGENCE_SERVICE] = target_db
    _stage_via_module(target_db, source_archive, controller)
    controller.fail_start = True
    status = database_transfer.apply_pending_restore(target_db, controller=controller)
    assert status is not None
    assert status["state"] == "failure"
    assert status["code"] == "intelligence_restart_failed"
    assert status["restored"] is True
    assert _probe(target_db) == "source"


def test_apply_restarts_intelligence_and_reports_import_failure(
    tmp_path: Path, monkeypatch, target_db, source_archive,
):
    controller = FakeController()
    controller.active[database_transfer.INTELLIGENCE_SERVICE] = True
    controller.db_paths[database_transfer.INTELLIGENCE_SERVICE] = target_db
    _stage_via_module(target_db, source_archive, controller)
    controller.calls.clear()

    def fail_import(*args, **kwargs):
        raise db_transfer.TransferError("simulated import failure", code="simulated")

    monkeypatch.setattr(database_transfer.db_transfer, "import_database", fail_import)
    status = database_transfer.apply_pending_restore(target_db, controller=controller)
    assert status is not None and status["state"] == "failure"
    assert status["code"] == "simulated"
    assert _probe(target_db) == "target"
    assert ("stop", database_transfer.INTELLIGENCE_SERVICE) in controller.calls
    assert ("start", database_transfer.INTELLIGENCE_SERVICE) in controller.calls
    assert not database_transfer.TransferPaths(target_db).pending_file.exists()


def test_apply_fails_closed_while_another_process_holds_the_db(
    tmp_path: Path, monkeypatch, target_db, source_archive,
):
    controller = FakeController()
    _stage_via_module(target_db, source_archive, controller)
    monkeypatch.setattr(database_transfer, "_db_holders", lambda _path: ["pid 4242 (writer)"])
    status = database_transfer.apply_pending_restore(target_db, controller=controller)
    assert status is not None and status["state"] == "failure"
    assert status["code"] == "database_in_use"
    assert "4242" in status["message"]
    assert _probe(target_db) == "target"


def test_apply_cleans_stale_sidecars_after_verifying_no_holders(
    tmp_path: Path, monkeypatch, target_db, source_archive,
):
    controller = FakeController()
    _stage_via_module(target_db, source_archive, controller)
    monkeypatch.setattr(database_transfer, "_db_holders", lambda _path: [])
    for suffix in ("-wal", "-shm"):
        target_db.with_name(target_db.name + suffix).write_text("stale", encoding="utf-8")
    status = database_transfer.apply_pending_restore(target_db, controller=controller)
    assert status is not None and status["state"] == "success"
    assert _probe(target_db) == "source"
    assert not target_db.with_name(target_db.name + "-wal").exists()
    assert not target_db.with_name(target_db.name + "-shm").exists()


@pytest.mark.parametrize("state, code", [
    ("running", "restore_interrupted"),
    ("scheduled", "restore_expired"),
]
)
def test_apply_reports_interrupted_or_expired_restore_without_changing_db(
    tmp_path: Path, target_db, source_archive, state, code,
):
    controller = FakeController()
    _stage_via_module(target_db, source_archive, controller)
    paths = database_transfer.TransferPaths(target_db)
    pending = json.loads(paths.pending_file.read_text())
    pending["state"] = state
    pending["scheduled_epoch"] = 1.0
    paths.pending_file.write_text(json.dumps(pending), encoding="utf-8")
    status = database_transfer.apply_pending_restore(target_db, controller=controller)
    assert status is not None and status["state"] == "failure"
    assert status["code"] == code
    assert _probe(target_db) == "target"
    assert not paths.pending_file.exists()


def test_status_expires_unconfirmed_upload(
    tmp_path: Path, target_db, source_archive,
):
    database_transfer.receive_and_preflight_restore(
        target_db, io.BytesIO(source_archive.read_bytes()), source_archive.stat().st_size,
    )
    paths = database_transfer.TransferPaths(target_db)
    pending = json.loads(paths.pending_file.read_text())
    pending["expires_epoch"] = 1.0
    paths.pending_file.write_text(json.dumps(pending), encoding="utf-8")
    payload = database_transfer.status_payload(target_db)
    assert payload["state"] == "idle"
    assert payload["pending"] is None
    assert payload["last_result"]["code"] == "restore_expired"
    assert not paths.pending_file.exists()
    assert not any(paths.staging_dir.iterdir())


def test_upload_size_cap_is_enforced_before_staging(tmp_path: Path, target_db):
    with pytest.raises(database_transfer.DatabaseTransferError) as excinfo:
        database_transfer.receive_and_preflight_restore(
            target_db, io.BytesIO(b""), 1024, max_bytes=256,
        )
    assert excinfo.value.status == 413
    assert excinfo.value.code == "upload_too_large"
    assert not database_transfer.TransferPaths(target_db).staging_dir.exists()


def test_preflight_rejects_older_schema_without_opening_target(tmp_path: Path):
    source = tmp_path / "old.db"
    _make_db_at(source, _migrations_through(tmp_path, "0050"), "old")
    archive = tmp_path / "old.tar.gz"
    _export(source, archive)
    target = tmp_path / "missing-target.db"
    with pytest.raises(db_transfer.TransferError) as excinfo:
        db_transfer.preflight_archive(archive)
    assert excinfo.value.code == "schema_mismatch"
    assert excinfo.value.details["archive_schema"] == "0050"
    assert excinfo.value.details["code_schema"] == db.discover_migrations()[-1].version
    assert not target.exists()
    assert not archive.with_name(archive.name + "-wal").exists()


def test_strict_code_schema_import_rejects_old_source_even_when_target_matches(
    tmp_path: Path,
):
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    _make_db_at(source, _migrations_through(tmp_path, "0050"), "old")
    _make_db_at(target, _migrations_through(tmp_path, "0050"), "old-target")
    archive = tmp_path / "old.tar.gz"
    _export(source, archive)
    result = db_transfer.import_database(archive, target, force=True, dry_run=True)
    assert result.dry_run
    with pytest.raises(db_transfer.TransferError) as excinfo:
        db_transfer.import_database(
            archive, target, force=True, strict_code_schema=True,
        )
    assert excinfo.value.code == "schema_mismatch"
    assert _probe(target) == "old-target"


def test_strict_code_schema_import_rejects_upgrade_and_local_config(tmp_path: Path):
    source = tmp_path / "source.db"
    target = tmp_path / "target.db"
    _make_db_at(source, _migrations_through(tmp_path, "0050"), "old")
    _seed(target, ROWS, "target")
    archive = tmp_path / "old.tar.gz"
    _export(source, archive)
    with pytest.raises(db_transfer.TransferError, match="cannot be combined"):
        db_transfer.import_database(
            archive, target, force=True, upgrade=True, strict_code_schema=True,
        )
    current_source = tmp_path / "current.db"
    _seed(current_source, ROWS, "current")
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "llm.local.toml").write_text("model = \"x\"\n", encoding="utf-8")
    local_archive = tmp_path / "local.tar.gz"
    db_transfer.export_database(
        current_source, local_archive, include_local_config=True, config_dir=config_dir,
    )
    with pytest.raises(db_transfer.TransferError) as excinfo:
        db_transfer.import_database(
            local_archive, target, force=True, strict_code_schema=True,
        )
    assert excinfo.value.code == "local_config_not_allowed"
    assert _probe(target) == "target"


def test_service_control_uses_no_ask_password_and_no_block_restart(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(args, **kwargs):
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(database_transfer.subprocess, "run", fake_run)
    controller = database_transfer.SystemdServiceController()
    controller.stop("unit")
    controller.start("unit")
    controller.restart_web("unit")
    assert calls == [
        ["systemctl", "--no-ask-password", "stop", "unit"],
        ["systemctl", "--no-ask-password", "start", "unit"],
        ["systemctl", "--no-ask-password", "restart", "--no-block", "unit"],
    ]


def test_exec_start_parsing_finds_the_global_db_argument():
    value = (
        "{ path=/repo/.venv/bin/strength-coach ; "
        "argv[]=/repo/.venv/bin/strength-coach --db /repo/data/coach.db "
        "intelligence serve --config /home/x/intel.yaml ; ignore_errors=no }"
    )
    args = database_transfer._exec_start_args(value)
    assert database_transfer._db_argument(args) == "/repo/data/coach.db"


def test_database_panel_documents_the_macos_cli_restore():
    page = (Path(__file__).resolve().parents[1] / "strength_coach/web/static/index.html").read_text(
        encoding="utf-8",
    )
    assert "On macOS" in page
    assert "tools/db_transfer.py import --archive" in page
    assert "--dry-run --strict-code-schema" in page
    assert "--force --strict-code-schema" in page
    assert "--include-local-config" in page  # explicitly says not to add it
    assert "coach.db-wal" in page and "coach.db-shm" in page


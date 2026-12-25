"""Save and restore the SQLite database from the web UI.

The archive semantics stay in :mod:`tools.db_transfer`. This module adds the web-only pieces:
private staging uploads, strict-code-schema preflight, a serialized restore request and a
startup resume that replaces the database while the web service is restarting (before the new
process opens SQLite), then reports the result through a small status file.
"""

from __future__ import annotations

import contextlib
import datetime
import fcntl
import io
import json
import logging
import os
import re
import secrets
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Generator
from pathlib import Path
from typing import Any, Protocol

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools import db_transfer  # noqa: E402 - ROOT must be on sys.path first

LOGGER = logging.getLogger(__name__)

WEB_SERVICE = "strength-coach-web.service"
INTELLIGENCE_SERVICE = "strength-intelligence-mcp.service"
MAX_RESTORE_BYTES = 2 * 1024 * 1024 * 1024
STAGED_TTL_SECONDS = 60 * 60
SCHEDULED_TTL_SECONDS = 10 * 60
EXPORT_NAME = re.compile(r"^coach-db-\d{8}-\d{6}(?:-\d+)?\.tar\.gz$")
STAGED_NAME = re.compile(r"^upload-[0-9a-f]{32}\.tar\.gz$")


class DatabaseTransferError(RuntimeError):
    """A web database transfer failed with a user-facing code and HTTP status hint."""

    code = "database_transfer_error"
    status = 400

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status: int | None = None,
        details: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        self.details = dict(details or {})


class TransferInProgress(DatabaseTransferError):
    """Another export or restore already holds the transfer lock."""

    code = "transfer_in_progress"
    status = 409


class DatabaseTransferNotFound(DatabaseTransferError):
    """The requested export archive is not in the export directory."""

    code = "not_found"
    status = 404


class ServiceControlError(DatabaseTransferError):
    """The web service could not be stopped, started or inspected."""

    code = "service_control_failed"
    status = 503


class RestoreStateError(DatabaseTransferError):
    """The restore request is missing, stale, expired or already scheduled."""

    code = "restore_conflict"
    status = 409


_STATUS_BY_CODE = {
    "not_found": 404,
    "schema_mismatch": 409,
    "database_in_use": 409,
    "transfer_in_progress": 409,
}


def is_transfer_error(exc: Exception) -> bool:
    """True for a web transfer error or a db_transfer utility rejection."""
    return isinstance(exc, (DatabaseTransferError, db_transfer.TransferError))


def error_response(exc: Exception) -> tuple[int, str, str | None, dict[str, str]]:
    """Return HTTP status, message, error code and details for a transfer failure."""
    if isinstance(exc, DatabaseTransferError):
        return exc.status, str(exc), exc.code, dict(exc.details)
    if isinstance(exc, db_transfer.TransferError):
        details = {str(key): str(value) for key, value in exc.details.items()}
        status = _STATUS_BY_CODE.get(exc.code, 400)
        return status, str(exc), exc.code, details
    return 500, str(exc), None, {}


class ServiceController(Protocol):
    """The systemd operations the restore flow needs."""

    def is_active(self, unit: str) -> bool:
        """Return whether the unit is active."""
        ...

    def stop(self, unit: str) -> None:
        """Stop the unit and wait for it to become inactive."""
        ...

    def start(self, unit: str) -> None:
        """Start the unit and wait for the request to complete."""
        ...

    def restart_web(self, unit: str) -> None:
        """Schedule a restart of the web unit without blocking on the job."""
        ...

    def service_db_path(self, unit: str) -> Path | None:
        """Return the database path passed to the unit, or None when unknown."""
        ...


class SystemdServiceController:
    """Run the permitted systemctl operations as the current service user."""

    def _run(self, *args: str, timeout: float = 60) -> subprocess.CompletedProcess[str]:
        """Run one systemctl command without prompting for authentication."""
        try:
            return subprocess.run(
                ["systemctl", "--no-ask-password", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except FileNotFoundError as exc:
            raise ServiceControlError("systemctl is not available on this host") from exc
        except subprocess.TimeoutExpired as exc:
            raise ServiceControlError(f"systemctl {args[0]} timed out") from exc

    @staticmethod
    def _failure(action: str, result: subprocess.CompletedProcess[str]) -> str:
        """Return a short systemctl failure message."""
        detail = (result.stderr or result.stdout or "").strip().replace("\n", " ")
        return f"systemctl {action} failed: {detail or 'exit ' + str(result.returncode)}"

    def is_active(self, unit: str) -> bool:
        """Return whether the unit is active, treating inactive/unknown as false."""
        result = self._run("is-active", "--quiet", unit, timeout=15)
        if result.returncode == 0:
            return True
        if result.returncode in (3, 4):
            return False
        raise ServiceControlError(self._failure("is-active", result))

    def stop(self, unit: str) -> None:
        """Stop the unit and fail when the command does not succeed."""
        result = self._run("stop", unit)
        if result.returncode != 0:
            raise ServiceControlError(self._failure("stop", result))

    def start(self, unit: str) -> None:
        """Start the unit and fail when the command does not succeed."""
        result = self._run("start", unit)
        if result.returncode != 0:
            raise ServiceControlError(self._failure("start", result))

    def restart_web(self, unit: str) -> None:
        """Queue a restart of the web unit; the caller is expected to be replaced."""
        result = self._run("restart", "--no-block", unit, timeout=30)
        if result.returncode != 0:
            raise ServiceControlError(self._failure("restart", result))

    def _show(self, unit: str, prop: str) -> str:
        """Read one systemd property value."""
        result = self._run("show", "-p", prop, "--value", unit, timeout=15)
        if result.returncode != 0:
            raise ServiceControlError(self._failure("show", result))
        return result.stdout.strip()

    def service_db_path(self, unit: str) -> Path | None:
        """Resolve the --db argument of the active unit process or its ExecStart."""
        if not self.is_active(unit):
            return None
        main_pid = self._show(unit, "MainPID")
        if main_pid.isdigit() and int(main_pid) > 0:
            candidate, cwd = _proc_db_argument(int(main_pid))
            if candidate is not None:
                return _resolve_service_path(candidate, cwd)
        exec_start = self._show(unit, "ExecStart")
        args = _exec_start_args(exec_start)
        candidate = _db_argument(args)
        if candidate is None:
            return None
        working = self._show(unit, "WorkingDirectory")
        return _resolve_service_path(candidate, Path(working or "/"))


def _proc_db_argument(pid: int) -> tuple[str | None, Path]:
    """Read one process command line and working directory for its --db argument."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        args = [part.decode("utf-8", "replace") for part in raw.split(b"\0") if part]
        cwd = Path(os.readlink(f"/proc/{pid}/cwd"))
    except OSError:
        return None, Path("/")
    return _db_argument(args), cwd


def _exec_start_args(value: str) -> list[str]:
    """Extract the argv list from one `systemctl show -p ExecStart` value."""
    match = re.search(r"argv\[\]=(.*?);\s*ignore_errors=", value, re.S)
    if not match:
        return []
    try:
        return shlex.split(match.group(1))
    except ValueError:
        return []


def _db_argument(args: list[str]) -> str | None:
    """Return the value of --db/--db= from a command line, if present."""
    for index, arg in enumerate(args):
        if arg == "--db" and index + 1 < len(args):
            return args[index + 1]
        if arg.startswith("--db="):
            return arg.split("=", 1)[1]
    return None


def _resolve_service_path(candidate: str, base: Path) -> Path:
    """Resolve a service command-line path against its working directory."""
    path = Path(candidate).expanduser()
    if not path.is_absolute():
        path = base / path
    return path.resolve(strict=False)


class TransferPaths:
    """Filesystem locations for exports, private staging and restore state."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path).expanduser().resolve()

    @property
    def root(self) -> Path:
        """Private state directory beside the live database."""
        return self.db_path.parent / ".db-transfer"

    @property
    def staging_dir(self) -> Path:
        """Directory holding uploaded staging archives."""
        return self.root / "staging"

    @property
    def exports_dir(self) -> Path:
        """Directory holding downloadable Save DB archives."""
        return self.db_path.parent / "exports"

    @property
    def pending_file(self) -> Path:
        """JSON document for the single pending or scheduled restore."""
        return self.root / "pending.json"

    @property
    def status_file(self) -> Path:
        """JSON document for the most recent restore result."""
        return self.root / "status.json"

    @property
    def lock_file(self) -> Path:
        """Serialization lock for exports and restore operations."""
        return self.root / "lock"

    def ensure(self) -> None:
        """Create the private state and staging directories with mode 0700."""
        for directory in (self.root, self.staging_dir):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(directory, 0o700)

    def ensure_exports(self) -> None:
        """Create the export directory with private permissions."""
        self.exports_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.exports_dir, 0o700)

    def staged_path(self, name: str) -> Path:
        """Resolve one generated staging filename, refusing arbitrary paths."""
        if not STAGED_NAME.fullmatch(name):
            raise DatabaseTransferError("invalid staged archive name", code="invalid_staging")
        target = (self.staging_dir / name).resolve(strict=False)
        if target.parent != self.staging_dir.resolve(strict=False):
            raise DatabaseTransferError("staged archive escapes its directory", code="invalid_staging")
        return target


def _utc_now() -> str:
    """Return the current UTC timestamp in the manifest format."""
    return datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write a private 0600 JSON document."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.chmod(temporary, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(temporary, path)
        os.chmod(path, 0o600)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _read_json(path: Path) -> dict[str, Any] | None:
    """Read one JSON object, or return None when the file does not exist."""
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RestoreStateError(f"restore state file is unreadable: {path.name}") from exc
    if not isinstance(payload, dict):
        raise RestoreStateError(f"restore state file is malformed: {path.name}")
    return payload


def _read_pending(paths: TransferPaths) -> dict[str, Any] | None:
    """Read the pending restore document."""
    return _read_json(paths.pending_file)


_PROCESS_LOCK = threading.Lock()


@contextlib.contextmanager
def _transfer_lock(paths: TransferPaths, *, timeout: float = 0.0) -> Generator[None]:
    """Serialize exports and restores with a process lock and a file lock."""
    paths.ensure()
    if not _PROCESS_LOCK.acquire(blocking=False):
        raise TransferInProgress("another database transfer is already in progress")
    descriptor = -1
    try:
        descriptor = os.open(paths.lock_file, os.O_RDWR | os.O_CREAT, 0o600)
        os.chmod(paths.lock_file, 0o600)
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError as exc:
                if time.monotonic() >= deadline:
                    raise TransferInProgress(
                        "another database transfer is already in progress"
                    ) from exc
                time.sleep(0.05)
        yield
    finally:
        if descriptor >= 0:
            with contextlib.suppress(OSError):
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            with contextlib.suppress(OSError):
                os.close(descriptor)
        _PROCESS_LOCK.release()


def _public_pending(pending: dict[str, Any]) -> dict[str, Any]:
    """Return the pending fields the UI may see (never a server path)."""
    keys = (
        "token", "state", "source_latest", "source_fingerprint_sha256",
        "source_migration_count", "code_latest", "code_fingerprint_sha256",
        "app_version", "archive_created_at", "archive_source_name", "db_sha256",
        "db_bytes", "format_version", "upload_bytes", "uploaded_at", "expires_at",
        "scheduled_at",
    )
    return {key: pending.get(key) for key in keys if key in pending}


def _record_status(paths: TransferPaths, *, state: str, message: str, **extra: Any) -> dict[str, Any]:
    """Write and return the small restore result document."""
    payload: dict[str, Any] = {"state": state, "message": message, "timestamp": _utc_now()}
    payload.update(extra)
    try:
        _write_json(paths.status_file, payload)
    except OSError:
        LOGGER.exception("could not write the database restore status file")
    return payload


def _read_status(paths: TransferPaths) -> dict[str, Any] | None:
    """Read the last restore result, tolerating a missing or unreadable file."""
    try:
        return _read_json(paths.status_file)
    except RestoreStateError:
        LOGGER.warning("database restore status file is unreadable")
        return None


def _expired(pending: dict[str, Any], key: str, now: float) -> bool:
    """True when the stored expiry epoch is missing or at/before now."""
    value = pending.get(key)
    if value is None:
        return True
    try:
        return float(str(value)) <= now
    except (TypeError, ValueError):
        return True


def _scheduled_expired(pending: dict[str, Any], now: float) -> bool:
    """True when the scheduled restore is older than its restart window."""
    value = pending.get("scheduled_epoch")
    if value is None:
        return True
    try:
        scheduled = float(str(value))
    except (TypeError, ValueError):
        return True
    return scheduled + SCHEDULED_TTL_SECONDS <= now


def _cleanup_after_attempt(paths: TransferPaths, pending: dict[str, Any]) -> None:
    """Delete the staged archive and pending document, keeping any pre-transfer backup."""
    archive = pending.get("archive_file")
    if isinstance(archive, str):
        with contextlib.suppress(DatabaseTransferError, OSError):
            paths.staged_path(archive).unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        paths.pending_file.unlink(missing_ok=True)


def _cleanup_orphan_staging(paths: TransferPaths) -> None:
    """Remove generated staging files left without a pending document."""
    if not paths.staging_dir.is_dir():
        return
    for path in paths.staging_dir.iterdir():
        if path.is_file() and STAGED_NAME.fullmatch(path.name):
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        paths.pending_file.unlink(missing_ok=True)


def _maybe_expire_staged(paths: TransferPaths, now: float) -> None:
    """Best-effort cleanup of an unconfirmed upload that passed its expiry."""
    if not paths.pending_file.exists():
        return
    try:
        with _transfer_lock(paths):
            pending = _read_pending(paths)
            if pending is None:
                return
            if pending.get("state") != "awaiting_confirmation":
                return
            if not _expired(pending, "expires_epoch", now):
                return
            _cleanup_after_attempt(paths, pending)
            _record_status(
                paths,
                state="failure",
                message="Uploaded archive expired before confirmation; upload it again.",
                code="restore_expired",
            )
    except (TransferInProgress, DatabaseTransferError, OSError):
        return


def _sidecar_paths(db_path: Path) -> tuple[Path, Path]:
    """Return the SQLite WAL and shared-memory sidecar paths."""
    return (
        db_path.with_name(db_path.name + "-wal"),
        db_path.with_name(db_path.name + "-shm"),
    )


def _db_holders(db_path: Path) -> list[str]:
    """List other processes that currently hold the database or its sidecars."""
    proc = Path("/proc")
    if not proc.is_dir():
        return []
    target = db_path.resolve(strict=False)
    watched = {str(target), str(target) + "-wal", str(target) + "-shm"}
    self_pid = os.getpid()
    holders: list[str] = []
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == self_pid:
            continue
        try:
            descriptors = list((entry / "fd").iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                link = os.readlink(descriptor)
            except OSError:
                continue
            if link.endswith(" (deleted)"):
                link = link[: -len(" (deleted)")]
            if link.startswith("/"):
                link = os.path.realpath(link)
            if link in watched:
                try:
                    comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
                except OSError:
                    comm = "?"
                holders.append(f"pid {pid} ({comm})")
                break
    return sorted(set(holders))


def _checkpoint_sidecars(db_path: Path) -> None:
    """Consume stale WAL content after callers verified no process holds the database."""
    try:
        with contextlib.closing(sqlite3.connect(str(db_path), timeout=0)) as connection:
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.Error as exc:
        raise DatabaseTransferError(
            f"could not clear stale WAL sidecar files: {exc}",
            code="database_in_use",
            status=409,
        ) from exc


def _prepare_target(db_path: Path) -> None:
    """Fail closed unless the target is offline, unheld and free of sidecars."""
    if not db_path.is_file():
        raise DatabaseTransferError(
            f"target database not found: {db_path.name}",
            code="not_found",
            status=500,
        )
    holders = _db_holders(db_path)
    if holders:
        raise DatabaseTransferError(
            "target database is still held by " + ", ".join(holders) + "; restore aborted",
            code="database_in_use",
            status=409,
        )
    if any(path.exists() for path in _sidecar_paths(db_path)):
        _checkpoint_sidecars(db_path)
        remaining = [path.name for path in _sidecar_paths(db_path) if path.exists()]
        if remaining:
            raise DatabaseTransferError(
                "target database sidecar files remain after stopping the app: "
                + ", ".join(remaining) + "; restore aborted",
                code="database_in_use",
                status=409,
            )
    holders = _db_holders(db_path)
    if holders:
        raise DatabaseTransferError(
            "target database is still held by " + ", ".join(holders) + "; restore aborted",
            code="database_in_use",
            status=409,
        )
    try:
        db_transfer.require_not_in_use(db_path)
    except db_transfer.TransferError as exc:
        raise DatabaseTransferError(str(exc), code=exc.code, status=409) from exc


def status_payload(db_path: str | Path) -> dict[str, Any]:
    """Return the current pending state, last result and running code schema."""
    paths = TransferPaths(db_path)
    now = time.time()
    _maybe_expire_staged(paths, now)
    code = db_transfer.local_fingerprint()
    last_result = _read_status(paths)
    try:
        pending = _read_pending(paths)
    except DatabaseTransferError as exc:
        return {
            "state": "failure",
            "message": str(exc),
            "pending": None,
            "last_result": last_result,
            "code_schema": _schema_public(code),
        }
    state = "idle"
    message = ""
    if pending is not None:
        pending_state = pending.get("state")
        if pending_state == "awaiting_confirmation":
            state = "awaiting_confirmation"
            message = "Archive checked; waiting for confirmation before replacing the database."
        elif pending_state == "scheduled":
            state = "restarting"
            message = "The web service is restarting to apply the restore."
        elif pending_state == "running":
            state = "running"
            message = "The database restore is running."
        else:
            state = "restore_state_unknown"
            message = "The restore request is in an unrecognized state."
    return {
        "state": state,
        "message": message,
        "pending": _public_pending(pending) if pending is not None else None,
        "last_result": last_result,
        "code_schema": _schema_public(code),
    }


def _schema_public(fingerprint: db_transfer.SchemaFingerprint) -> dict[str, Any]:
    """Return the schema facts the UI displays."""
    return {
        "latest": fingerprint.latest,
        "fingerprint_sha256": fingerprint.digest,
        "migrations": len(fingerprint.migrations),
    }


def create_export(db_path: str | Path) -> dict[str, Any]:
    """Create an unencrypted DB-only archive from the live database."""
    paths = TransferPaths(db_path)
    with _transfer_lock(paths):
        if paths.pending_file.exists():
            raise TransferInProgress(
                "a database restore is pending; finish or cancel it before saving the database"
            )
        paths.ensure_exports()
        stamp = time.strftime("%Y%m%d-%H%M%S")
        archive = paths.exports_dir / f"coach-db-{stamp}.tar.gz"
        counter = 1
        while archive.exists():
            archive = paths.exports_dir / f"coach-db-{stamp}-{counter}.tar.gz"
            counter += 1
        try:
            result = db_transfer.export_database(
                paths.db_path,
                archive,
                force=False,
                include_local_config=False,
            )
        except Exception:
            with contextlib.suppress(OSError):
                archive.unlink(missing_ok=True)
            raise
        os.chmod(result.archive, 0o600)
        size = result.archive.stat().st_size
    return {
        "name": result.archive.name,
        "bytes": size,
        "db_bytes": result.db_bytes,
        "db_sha256": result.db_sha256,
        "schema_latest": result.fingerprint.latest,
        "schema_fingerprint_sha256": result.fingerprint.digest,
        "download_url": f"/api/database/exports/{result.archive.name}",
        "warning": "The archive is unencrypted and contains personal health data.",
    }


def download_path(db_path: str | Path, name: str) -> Path:
    """Resolve one export name inside the export directory, refusing any other path."""
    paths = TransferPaths(db_path)
    if not EXPORT_NAME.fullmatch(name):
        raise DatabaseTransferNotFound("export archive not found")
    exports = paths.exports_dir.resolve(strict=False)
    candidate = (paths.exports_dir / name).resolve(strict=False)
    if candidate.parent != exports or not candidate.is_file():
        raise DatabaseTransferNotFound("export archive not found")
    return candidate


def receive_and_preflight_restore(
    db_path: str | Path,
    reader: io.BufferedIOBase,
    content_length: int,
    *,
    max_bytes: int = MAX_RESTORE_BYTES,
) -> dict[str, Any]:
    """Stream an upload to private staging, preflight it and return the pending request."""
    if content_length <= 0:
        raise DatabaseTransferError("archive upload is empty", code="empty_upload")
    if content_length > max_bytes:
        limit = max_bytes // (1024 * 1024)
        raise DatabaseTransferError(
            f"archive exceeds the {limit} MiB upload limit",
            code="upload_too_large",
            status=413,
        )
    paths = TransferPaths(db_path)
    with _transfer_lock(paths):
        if _read_pending(paths) is not None:
            raise TransferInProgress(
                "a database restore is already pending; confirm, cancel or wait for it to finish"
            )
        paths.ensure()
        name = f"upload-{uuid.uuid4().hex}.tar.gz"
        staged = paths.staged_path(name)
        descriptor = os.open(staged, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            remaining = content_length
            with os.fdopen(descriptor, "wb") as handle:
                while remaining > 0:
                    chunk = reader.read(min(1024 * 1024, remaining))
                    if not chunk:
                        raise DatabaseTransferError(
                            "upload ended before Content-Length was reached",
                            code="incomplete_upload",
                        )
                    handle.write(chunk)
                    remaining -= len(chunk)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(staged, 0o600)
            preflight = db_transfer.preflight_archive(staged)
            token = secrets.token_urlsafe(32)
            now = time.time()
            pending = {
                "token": token,
                "state": "awaiting_confirmation",
                "archive_file": name,
                "upload_bytes": content_length,
                "uploaded_at": _utc_now(),
                "uploaded_epoch": now,
                "expires_at": datetime.datetime.fromtimestamp(
                    now + STAGED_TTL_SECONDS, tz=datetime.UTC
                ).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "expires_epoch": now + STAGED_TTL_SECONDS,
                "source_latest": preflight.source.latest,
                "source_fingerprint_sha256": preflight.source.digest,
                "source_migration_count": len(preflight.source.migrations),
                "code_latest": preflight.code.latest,
                "code_fingerprint_sha256": preflight.code.digest,
                "app_version": preflight.app_version,
                "archive_created_at": preflight.created_at,
                "archive_source_name": preflight.source_name,
                "db_sha256": preflight.db_sha256,
                "db_bytes": preflight.db_bytes,
                "format_version": preflight.format_version,
            }
            _write_json(paths.pending_file, pending)
        except Exception:
            with contextlib.suppress(OSError):
                staged.unlink(missing_ok=True)
            raise
    LOGGER.info(
        "database restore upload preflighted: %s bytes, schema %s",
        content_length, preflight.source.latest,
    )
    return {"pending": _public_pending(pending)}


def confirm_restore(
    db_path: str | Path,
    token: str,
    *,
    controller: ServiceController | None = None,
) -> dict[str, Any]:
    """Confirm a preflighted upload and schedule the web-service restart."""
    controller = controller or SystemdServiceController()
    paths = TransferPaths(db_path)
    with _transfer_lock(paths):
        pending = _read_pending(paths)
        if pending is None:
            raise RestoreStateError(
                "no database restore is awaiting confirmation; upload an archive first",
                code="no_pending_restore",
            )
        if pending.get("state") != "awaiting_confirmation":
            raise RestoreStateError(
                "this restore is already scheduled or running",
                code="restore_already_scheduled",
            )
        expected = pending.get("token")
        if not isinstance(expected, str) or not secrets.compare_digest(expected, token):
            raise RestoreStateError(
                "the restore confirmation is stale; reload and upload the archive again",
                code="invalid_restore_token",
            )
        if _expired(pending, "expires_epoch", time.time()):
            _cleanup_after_attempt(paths, pending)
            _record_status(
                paths,
                state="failure",
                message="Uploaded archive expired before confirmation; upload it again.",
                code="restore_expired",
            )
            raise RestoreStateError(
                "the uploaded archive expired; upload it again",
                code="restore_expired",
            )
        archive_name = pending.get("archive_file")
        if not isinstance(archive_name, str):
            _cleanup_after_attempt(paths, pending)
            raise RestoreStateError("staged archive is missing", code="staged_archive_missing")
        staged = paths.staged_path(archive_name)
        if not staged.is_file():
            _cleanup_after_attempt(paths, pending)
            raise RestoreStateError("staged archive is missing", code="staged_archive_missing")
        try:
            preflight = db_transfer.preflight_archive(staged)
        except db_transfer.TransferError:
            _cleanup_after_attempt(paths, pending)
            raise
        if (
            preflight.source.digest != pending.get("source_fingerprint_sha256")
            or preflight.db_sha256 != pending.get("db_sha256")
        ):
            _cleanup_after_attempt(paths, pending)
            raise RestoreStateError(
                "the staged archive changed after validation; upload it again",
                code="staged_archive_changed",
            )
        pending["state"] = "scheduled"
        pending["scheduled_at"] = _utc_now()
        pending["scheduled_epoch"] = time.time()
        _write_json(paths.pending_file, pending)
        try:
            controller.restart_web(WEB_SERVICE)
        except ServiceControlError as exc:
            pending["state"] = "awaiting_confirmation"
            pending.pop("scheduled_at", None)
            pending.pop("scheduled_epoch", None)
            _write_json(paths.pending_file, pending)
            message = f"web service restart failed; restore was not scheduled: {exc}"
            _record_status(
                paths,
                state="failure",
                message=message,
                code="service_restart_failed",
                restored=False,
            )
            raise ServiceControlError(message, code="service_restart_failed") from exc
    return {
        "ok": True,
        "state": "restarting",
        "message": "The web service is restarting to apply the restore.",
        "pending": _public_pending(pending),
    }


def cancel_restore(db_path: str | Path, token: str) -> dict[str, Any]:
    """Discard an awaiting-confirmation upload without touching the database."""
    paths = TransferPaths(db_path)
    with _transfer_lock(paths):
        pending = _read_pending(paths)
        if pending is None:
            raise RestoreStateError("no database restore is awaiting confirmation", code="no_pending_restore")
        if pending.get("state") != "awaiting_confirmation":
            raise RestoreStateError(
                "the restore is already scheduled or running and cannot be cancelled",
                code="restore_already_scheduled",
            )
        expected = pending.get("token")
        if not isinstance(expected, str) or not secrets.compare_digest(expected, token):
            raise RestoreStateError(
                "the restore request is stale; reload and try again",
                code="invalid_restore_token",
            )
        _cleanup_after_attempt(paths, pending)
        _record_status(
            paths,
            state="canceled",
            message="Uploaded archive was discarded; the database was not changed.",
            code="restore_canceled",
            restored=False,
        )
    return {"ok": True, "state": "canceled"}


def apply_pending_restore(
    db_path: str | Path,
    *,
    controller: ServiceController | None = None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Apply a scheduled restore at web-service startup, before SQLite is opened.

    An upload awaiting confirmation is left alone. A previously running attempt is reported as
    interrupted and never retried. Failures are written to the status file and never prevent
    the newly started web service from serving.
    """
    paths = TransferPaths(db_path)
    if not paths.pending_file.exists():
        return None
    controller = controller or SystemdServiceController()
    try:
        with _transfer_lock(paths, timeout=5.0):
            return _apply_pending_locked(paths, controller, time.time() if now is None else now)
    except TransferInProgress as exc:
        return _record_status(
            paths,
            state="failure",
            message=f"database restore could not start: {exc}",
            code="transfer_in_progress",
            restored=False,
        )
    except DatabaseTransferError as exc:
        _cleanup_orphan_staging(paths)
        return _record_status(
            paths,
            state="failure",
            message=f"database restore state is unreadable: {exc}",
            code=exc.code,
            restored=False,
        )
    except Exception as exc:
        LOGGER.exception("database restore failed before the status record was written")
        _cleanup_orphan_staging(paths)
        return _record_status(
            paths,
            state="failure",
            message=f"database restore failed before completion: {exc}",
            code="restore_failed",
            restored=False,
        )


def _apply_pending_locked(
    paths: TransferPaths,
    controller: ServiceController,
    now: float,
) -> dict[str, Any] | None:
    """Apply the pending restore while the transfer lock is held."""
    pending = _read_pending(paths)
    if pending is None:
        return None
    state = pending.get("state")
    if state == "awaiting_confirmation":
        return None
    if state == "running":
        _cleanup_after_attempt(paths, pending)
        return _record_status(
            paths,
            state="failure",
            message=(
                "database restore was interrupted before completion; the database may be "
                "unchanged or already restored; inspect the pre-transfer backup"
            ),
            code="restore_interrupted",
            restored=False,
        )
    if state != "scheduled":
        _cleanup_after_attempt(paths, pending)
        return _record_status(
            paths,
            state="failure",
            message="database restore request is in an unrecognized state; nothing was changed",
            code="restore_state_unknown",
            restored=False,
        )
    if _scheduled_expired(pending, now):
        _cleanup_after_attempt(paths, pending)
        return _record_status(
            paths,
            state="failure",
            message="database restore request expired before it could run; the database was not changed",
            code="restore_expired",
            restored=False,
        )
    archive_name = pending.get("archive_file")
    if not isinstance(archive_name, str):
        _cleanup_after_attempt(paths, pending)
        return _record_status(
            paths,
            state="failure",
            message="staged archive is missing; the database was not changed",
            code="staged_archive_missing",
            restored=False,
        )
    try:
        staged = paths.staged_path(archive_name)
    except DatabaseTransferError as exc:
        _cleanup_after_attempt(paths, pending)
        return _record_status(
            paths, state="failure", message=str(exc), code=exc.code, restored=False,
        )
    if not staged.is_file():
        _cleanup_after_attempt(paths, pending)
        return _record_status(
            paths,
            state="failure",
            message="staged archive is missing; the database was not changed",
            code="staged_archive_missing",
            restored=False,
        )
    try:
        preflight = db_transfer.preflight_archive(staged)
    except db_transfer.TransferError as exc:
        _cleanup_after_attempt(paths, pending)
        return _record_status(
            paths,
            state="failure",
            message=f"restore preflight failed; the database was not changed: {exc}",
            code=exc.code,
            details=exc.details,
            restored=False,
        )
    if (
        preflight.source.digest != pending.get("source_fingerprint_sha256")
        or preflight.db_sha256 != pending.get("db_sha256")
    ):
        _cleanup_after_attempt(paths, pending)
        return _record_status(
            paths,
            state="failure",
            message="staged archive changed after confirmation; the database was not changed",
            code="staged_archive_changed",
            restored=False,
        )
    pending["state"] = "running"
    pending["started_at"] = _utc_now()
    pending["started_epoch"] = now
    _write_json(paths.pending_file, pending)
    result: db_transfer.ImportResult | None = None
    error: Exception | None = None
    error_code = "database_restore_failed"
    intelligence_stopped = False
    intelligence_start_error: str | None = None
    try:
        if controller.is_active(INTELLIGENCE_SERVICE):
            intelligence_db = controller.service_db_path(INTELLIGENCE_SERVICE)
            if intelligence_db is None:
                raise ServiceControlError(
                    "cannot determine the database used by " + INTELLIGENCE_SERVICE
                    + "; restore aborted",
                    code="service_db_path_unknown",
                )
            if intelligence_db == paths.db_path:
                controller.stop(INTELLIGENCE_SERVICE)
                intelligence_stopped = True
                if controller.is_active(INTELLIGENCE_SERVICE):
                    raise ServiceControlError(
                        INTELLIGENCE_SERVICE + " is still active after stop; restore aborted",
                        code="service_stop_failed",
                    )
        _prepare_target(paths.db_path)
        result = db_transfer.import_database(
            staged,
            paths.db_path,
            force=True,
            strict_code_schema=True,
            include_local_config=False,
        )
    except Exception as exc:
        error = exc
        error_code = str(getattr(exc, "code", "") or error_code)
        if not isinstance(exc, (db_transfer.TransferError, DatabaseTransferError)):
            LOGGER.exception("database restore failed unexpectedly")
    finally:
        if intelligence_stopped:
            try:
                controller.start(INTELLIGENCE_SERVICE)
            except Exception as exc:
                intelligence_start_error = str(exc)
    backup_name = result.backup.name if result is not None and result.backup is not None else None
    source_latest = result.source.latest if result is not None else preflight.source.latest
    code_latest = preflight.code.latest
    if error is None and result is not None:
        message = (
            f"Database restored (schema {source_latest}); pre-restore backup "
            f"{backup_name or 'none'} retained."
        )
        if intelligence_start_error:
            message += (
                f" {INTELLIGENCE_SERVICE} failed to restart: {intelligence_start_error}"
            )
            _cleanup_after_attempt(paths, pending)
            return _record_status(
                paths,
                state="failure",
                message=message,
                code="intelligence_restart_failed",
                restored=True,
                backup=backup_name,
                source_schema=source_latest,
                code_schema=code_latest,
            )
        _cleanup_after_attempt(paths, pending)
        _record_status(
            paths,
            state="success",
            message=message,
            code="restore_completed",
            restored=True,
            backup=backup_name,
            source_schema=source_latest,
            code_schema=code_latest,
        )
        LOGGER.info("database restore completed: schema %s, backup %s", source_latest, backup_name)
        return _read_status(paths)
    message = f"Restore failed; the database was not changed: {error}"
    if result is not None:
        message = (
            f"Restore failed after replacement (schema {source_latest}); see the log and "
            f"pre-transfer backup {backup_name or 'none'}: {error}"
        )
    if intelligence_start_error:
        message += f"; {INTELLIGENCE_SERVICE} failed to restart: {intelligence_start_error}"
    _cleanup_after_attempt(paths, pending)
    status = _record_status(
        paths,
        state="failure",
        message=message,
        code=error_code,
        restored=result is not None,
        backup=backup_name,
        source_schema=source_latest,
        code_schema=code_latest,
    )
    LOGGER.warning("database restore failed: %s", message)
    return status

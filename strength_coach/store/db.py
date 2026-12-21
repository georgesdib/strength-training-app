"""SQLite connection setup and numbered migrations.

The store is the only module allowed to touch SQLite directly; everything above it talks to
`repositories`.

Two rules live here:

* **Migrations are the schema.** There is no separate `schema.sql` to drift from the
  migration files -- the schema is exactly the ordered sum of `migrations/*.sql`, and the
  applied checksums are recorded so an edited historical migration is caught rather than
  silently skipped.
* **Foreign keys are enforced per connection** (`PRAGMA foreign_keys = ON`), because SQLite
  defaults them off and a dangling `raw_id` would otherwise never be noticed.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from strength_coach.utils import paths

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

_SQLITE_IN_MEMORY = ":memory:"

_BOOKKEEPING_DDL = """
CREATE TABLE IF NOT EXISTS schema_migration (
    version    TEXT PRIMARY KEY,
    checksum   TEXT NOT NULL,
    applied_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
"""


class MigrationError(RuntimeError):
    """A migration is missing, out of order, or has been edited after being applied."""


@dataclass(frozen=True)
class Migration:
    """One ordered database migration and its application metadata."""

    version: str
    path: Path
    checksum: str

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")


def default_db_path() -> Path:
    """`data/coach.db`; already git-ignored via the `*.db` rule."""
    return paths.data_dir("coach.db")


def discover_migrations(migrations_dir: str | Path | None = None) -> list[Migration]:
    """Every `NNNN_name.sql` under the migrations directory, in version order."""
    directory = Path(migrations_dir or MIGRATIONS_DIR)
    if not directory.is_dir():
        raise MigrationError(f"migrations directory not found: {directory}")
    migrations: list[Migration] = []
    for path in sorted(directory.glob("*.sql")):
        version, _, _ = path.stem.partition("_")
        if not version.isdigit():
            raise MigrationError(f"migration name must start with a numeric version: {path.name}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        migrations.append(Migration(version=version, path=path, checksum=digest))
    if not migrations:
        raise MigrationError(f"no migrations found in {directory}")
    versions = [m.version for m in migrations]
    if len(set(versions)) != len(versions):
        raise MigrationError(f"duplicate migration versions: {versions}")
    if versions != sorted(versions):
        raise MigrationError(f"migrations are not in version order: {versions}")
    return migrations


def connect(path: str | Path | None = None) -> sqlite3.Connection:
    """Open (or create) the database with the pragmas the store depends on."""
    target: str | Path
    target = default_db_path() if path is None else path
    if isinstance(target, Path) and str(target) != _SQLITE_IN_MEMORY:
        target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), isolation_level=None)
    conn.row_factory = sqlite3.Row
    # Enforced per connection, and off by default in SQLite.
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    if str(target) != _SQLITE_IN_MEMORY:
        # WAL keeps a reader (the CLI) from blocking the writer (an import).
        conn.execute("PRAGMA journal_mode = WAL")
        # FULL makes a committed transaction durable across power loss. Set it on
        # every connection because synchronous is connection-local in SQLite.
        conn.execute("PRAGMA synchronous = FULL")
        # Keep SQLite's normal bounded auto-checkpoint policy explicit.
        conn.execute("PRAGMA wal_autocheckpoint = 1000")
        # The database contains personal training and device-token digests. Tighten
        # the main file and any sidecars already created by SQLite.
        db_path = Path(target)
        for candidate in (
            db_path, Path(str(db_path) + "-wal"), Path(str(db_path) + "-shm")
        ):
            try:
                if candidate.exists():
                    candidate.chmod(0o600)
            except OSError:
                # Permission hardening must not make an otherwise readable DB unusable;
                # deployment diagnostics can report an unexpected filesystem policy.
                pass
    return conn


def maintain(conn: sqlite3.Connection) -> dict[str, object]:
    """Run bounded SQLite maintenance and fail loudly on detected corruption.

    The passive checkpoint never waits for active readers or writers. quick_check(1)
    performs the lightweight integrity scan intended for a scheduled maintenance run.
    """
    checkpoint = conn.execute("PRAGMA wal_checkpoint(PASSIVE)").fetchone()
    checks = [str(row[0]) for row in conn.execute("PRAGMA quick_check(1)").fetchall()]
    failures = [result for result in checks if result.lower() != "ok"]
    if failures:
        raise sqlite3.DatabaseError(
            "SQLite quick_check detected integrity errors: " + "; ".join(failures)
        )
    return {
        "checkpoint": tuple(checkpoint) if checkpoint is not None else None,
        "integrity": "ok",
    }


def applied_migrations(conn: sqlite3.Connection) -> dict[str, str]:
    """Mapping of applied version -> recorded checksum."""
    conn.execute(_BOOKKEEPING_DDL)
    rows = conn.execute("SELECT version, checksum FROM schema_migration").fetchall()
    return {row["version"]: row["checksum"] for row in rows}


def _split_statements(sql: str) -> list[str]:
    """Split a migration script into complete statements.

    `executescript` cannot be used for an atomic migration: it implicitly commits any
    pending transaction first, so wrapping it in BEGIN/COMMIT does not make the script
    plus its checksum row one unit. `sqlite3.complete_statement` knows about trigger
    bodies and string literals, so accumulate until it reports a complete statement.
    """
    statements: list[str] = []
    buffer = ""
    for line in sql.splitlines(keepends=True):
        buffer += line
        if sqlite3.complete_statement(buffer):
            if buffer.strip():
                statements.append(buffer)
            buffer = ""
    if buffer.strip():
        statements.append(buffer)
    return statements


_TRANSACTION_CONTROL = re.compile(
    r"^\s*(?:--[^\n]*\n\s*)*(?:BEGIN(?:\s+(?:DEFERRED|IMMEDIATE|EXCLUSIVE))?"
    r"(?:\s+TRANSACTION)?|COMMIT|END(?:\s+TRANSACTION)?)\s*;?\s*$",
    re.IGNORECASE,
)

_FOREIGN_KEYS_PRAGMA = re.compile(
    r"^\s*(?:--[^\n]*\n\s*)*PRAGMA\s+foreign_keys\s*=\s*(ON|OFF)\s*;?\s*$",
    re.IGNORECASE,
)


def _database_file(conn: sqlite3.Connection) -> Path | None:
    """The on-disk file behind the main database, or None for in-memory/temporary."""
    for row in conn.execute("PRAGMA database_list"):
        if row[1] == "main" and row[2]:
            return Path(row[2])
    return None


def _snapshot_before_migration(
    conn: sqlite3.Connection, pending: list[Migration]
) -> Path | None:
    """Copy the database beside itself before pending migrations touch it.

    Only for an existing, non-empty file database that already has migrations applied:
    a fresh database has no history to protect, and an in-memory one has no file. The
    SQLite backup API is used rather than a file copy so WAL content is included and a
    concurrent reader cannot produce a torn snapshot. Existing snapshots are never
    overwritten; a numeric suffix disambiguates same-second runs.
    """
    path = _database_file(conn)
    if path is None or not path.is_file() or path.stat().st_size == 0:
        return None
    stamp = dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    span = pending[0].version if len(pending) == 1 else (
        f"{pending[0].version}-to-{pending[-1].version}"
    )
    candidate = path.with_name(f"{path.stem}.pre-migration-{span}-{stamp}{path.suffix}")
    suffix = 2
    while candidate.exists():
        candidate = path.with_name(
            f"{path.stem}.pre-migration-{span}-{stamp}-{suffix}{path.suffix}"
        )
        suffix += 1
    destination = sqlite3.connect(str(candidate))
    try:
        conn.backup(destination)
    finally:
        destination.close()
    return candidate


def _apply_migration(conn: sqlite3.Connection, migration: Migration) -> None:
    """Apply one migration and record its checksum in the same transaction.

    A failure anywhere in the script rolls the whole migration back, including the
    version row, so the database is never left half-migrated claiming the new version.
    `PRAGMA foreign_keys` is a no-op inside a transaction, so a migration that toggles
    it for a table rebuild (0038) has those statements run outside the transaction and
    the connection's setting restored afterwards.
    """
    statements = _split_statements(migration.sql)
    pragmas = [st for st in statements if _FOREIGN_KEYS_PRAGMA.match(st)]
    # Some migrations carry their own BEGIN IMMEDIATE/COMMIT pair; the runner's
    # transaction supersedes it, and the checksum row must land inside the same unit,
    # so embedded transaction control is dropped rather than nested.
    body = [
        st for st in statements
        if not _FOREIGN_KEYS_PRAGMA.match(st) and not _TRANSACTION_CONTROL.match(st)
    ]
    foreign_keys_was_on = bool(conn.execute("PRAGMA foreign_keys").fetchone()[0])
    try:
        for statement in pragmas:
            if _FOREIGN_KEYS_PRAGMA.match(statement).group(1).upper() == "OFF":
                conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute("BEGIN IMMEDIATE")
        try:
            for statement in body:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO schema_migration (version, checksum) VALUES (?, ?)",
                (migration.version, migration.checksum),
            )
        except BaseException:
            conn.rollback()
            raise
        conn.commit()
    finally:
        conn.execute(
            f"PRAGMA foreign_keys = {'ON' if foreign_keys_was_on else 'OFF'}"
        )


def migrate(
    conn: sqlite3.Connection,
    migrations_dir: str | Path | None = None,
) -> list[str]:
    """Apply pending migrations; return the versions applied by this call.

    Re-running is a no-op. An already-applied migration whose file has changed raises
    `MigrationError` instead of being skipped: otherwise two machines could run against
    different schemas while both reporting the same version. A database that has applied
    versions this code does not know is newer than the running code and is refused
    outright, rather than being opened and written to under an older schema. Before any
    pending migration runs against an existing file database, a snapshot is taken beside
    it; each migration then applies atomically with its checksum row.
    """
    migrations = discover_migrations(migrations_dir)
    applied = applied_migrations(conn)
    known = {migration.version for migration in migrations}

    unknown = sorted(set(applied) - known)
    if unknown:
        raise MigrationError(
            "database has applied migration version(s) unknown to this code: "
            f"{', '.join(unknown)}; the database is newer than the running code, "
            "refusing to open it"
        )
    for migration in migrations:
        recorded = applied.get(migration.version)
        if recorded is not None and recorded != migration.checksum:
            raise MigrationError(
                f"migration {migration.path.name} was edited after being applied "
                f"(recorded {recorded[:12]}, now {migration.checksum[:12]})"
            )

    pending = [m for m in migrations if m.version not in applied]
    if pending and applied:
        _snapshot_before_migration(conn, pending)

    newly_applied: list[str] = []
    for migration in pending:
        try:
            _apply_migration(conn, migration)
        except sqlite3.Error as exc:
            raise MigrationError(f"failed to apply {migration.path.name}: {exc}") from exc
        newly_applied.append(migration.version)

    return newly_applied


@contextmanager
def transaction(conn: sqlite3.Connection):
    """Run a unit of work atomically; use a savepoint when already in a transaction."""
    if conn.in_transaction:
        savepoint = f"sp_{id(conn)}"
        conn.execute(f"SAVEPOINT {savepoint}")
        try:
            yield
        except Exception:
            conn.execute(f"ROLLBACK TO {savepoint}")
            conn.execute(f"RELEASE {savepoint}")
            raise
        else:
            conn.execute(f"RELEASE {savepoint}")
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except Exception:
        conn.rollback()
        raise
    else:
        conn.commit()


class Store:
    """A migrated database connection. Use as a context manager."""

    def __init__(self, path: str | Path | None = None, *, auto_migrate: bool = True) -> None:
        self.path = path if path is not None else default_db_path()
        self.connection = connect(self.path)
        if auto_migrate:
            try:
                migrate(self.connection)
            except BaseException:
                self.connection.close()
                raise

    def close(self) -> None:
        """Checkpoint committed WAL pages opportunistically, then close the connection."""
        try:
            if not self.connection.in_transaction:
                filename = _database_file(self.connection)
                if filename is not None:
                    # PASSIVE never waits for readers/writers and is safe on request
                    # teardown; SQLite's auto-checkpoint remains the primary bound.
                    self.connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
        finally:
            self.connection.close()

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def tables(self) -> list[str]:
        """Return non-internal table names in deterministic alphabetical order."""
        rows = self.connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        return [row["name"] for row in rows]

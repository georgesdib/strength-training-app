# DATABASE TRANSFER FROM THE WEB UI

Status: implemented in the server; automated coverage uses a temp database and a fake systemd
controller. Manual ODROID acceptance (real `strength-coach-web.service` restart and intelligence
service handling) is still required with owner approval; see §7.

Settings → Database adds **Save DB** and **Restore DB** to the local web UI. It is separate from
the scheduled encrypted whole-repository backup in the portfolio repository: the scheduled
backup is unchanged and this panel accepts only unencrypted DB-transfer archives produced by Save
DB.

## 1. Save DB

**Save DB** calls `tools/db_transfer.py` (`export_database`, the same implementation as the CLI)
with `include_local_config=False`. It uses the utility's SQLite backup snapshot, writes
`data/exports/coach-db-YYYYmmdd-HHMMSS.tar.gz` with mode `0600`, and returns a private attachment
download (`Content-Disposition: attachment`, `Cache-Control: no-store`). The archive contains only
`coach.db` and `manifest.json`; it never includes `config/llm.local.toml`, `*.local.yaml` overlays
or any local config. Export works while the server is running.

The archive is **unencrypted and contains personal health data**. Store it privately, prefer
SSH/SFTP for transfer, and delete it when no longer needed. The UI states this warning next to
Save DB.

## 2. Restore DB

1. Upload a Save DB archive. The endpoint streams the request body to a mode-`0600` staging file
   under `data/.db-transfer/staging/` with a size cap; it does not buffer the archive in memory and
   does not accept server paths.
2. Preflight before touching the live database or service: archive format/manifest and format
   version, database checksum/size, SQLite integrity, no local-config entries, no GPG encryption,
   and an exact match between the **archive migration set** and the **running code migration set**.
   Old/newer or divergent schemas are rejected with both versions shown. No `--upgrade`,
   `--upgrade-fill` or `--create` path exists for the UI.
3. The UI shows the checked archive and requires explicit confirmation. Confirm serializes the job
   under the transfer lock and asks systemd for a no-block restart of
   `strength-coach-web.service`.
4. The restarted web process applies the pending restore **before** opening SQLite or starting
   background jobs. It verifies no other process holds the database, stops
   `strength-intelligence-mcp.service` when that unit uses the same database, drains/removes stale
   WAL sidecars only after verifying there is no holder, and runs
   `db_transfer.import_database(..., force=True, strict_code_schema=True, include_local_config=False)`.
   The utility re-verifies the archive and keeps its automatic `coach.db.pre-transfer-*` backup.
   The intelligence service is started again after the attempt.
5. The web process comes back up either way. The UI polls `GET /api/database/status`; after success
   it reloads so history/exercise pages read the restored data. Success or failure, the status file
   (`data/.db-transfer/status.json`, mode `0600`) records state, message, timestamp, schema versions
   and the pre-transfer backup name. Staging and pending files are removed; the pre-transfer backup
   is retained.

Restore is a whole-database replacement, not a merge. There is no schema migration, no local-config
restore, no merge and no `.tar.gz.gpg` support. If a restore fails at preflight, no database or
service change occurs. If import fails, the utility rolls the database back, the web service stays
up, the intelligence service is still restarted, and the UI reports the failure.

Fail-closed cases with clear UI errors: schema mismatch (archive vs code latest), wrong archive
format/version, checksum/size mismatch, local config present, GPG archive, incomplete/oversized
upload, database held by another process, WAL sidecars that cannot be cleared, service restart
failure, and an interrupted or expired restore. A previously `running` attempt is reported as
interrupted and is not retried automatically.

## 2a. macOS and other non-systemd hosts

The database archive itself is portable. On macOS, Save DB and its download work normally; the
in-page Restore DB confirmation does not, because it needs `systemctl` and
`strength-coach-web.service`. The panel says so and shows the commands to run after stopping the
web server (Ctrl-C in its terminal) from the repository root:

```bash
.venv/bin/python tools/db_transfer.py import --archive <path-to-save-db.tar.gz> \
  --db data/coach.db --dry-run --strict-code-schema
.venv/bin/python tools/db_transfer.py import --archive <path-to-save-db.tar.gz> \
  --db data/coach.db --force --strict-code-schema
```

The first command checks the archive and strict code schema without changing anything; the second
replaces the database and keeps the automatic `coach.db.pre-transfer-*` backup. A Save DB archive
contains no local config, so do not add `--include-local-config`. If the import reports that
`coach.db-wal` or `coach.db-shm` exists, confirm the web server is stopped, then remove those two
stale sidecar files and rerun; never remove them while a server is running. The web helper fails
closed on such hosts (503 `service_restart_failed`) and leaves the database and service untouched.

## 3. Service control and deployment notes

The restore relies on the service user being allowed to run
`systemctl --no-ask-password restart --no-block strength-coach-web.service` and to stop/start
`strength-intelligence-mcp.service` when both units share the database. This matches the ODROID
machine instructions for the project units. `systemd-run` transient units are **not** used (they
require interactive authentication for the service user on the ODROID); the restored service process
itself is the detached continuation after the restart. No new systemd unit or polkit rule is
required for this flow. If the service-control path is denied on another host, confirmation fails
closed with a clear error and the database/service stay untouched; install the required unit
permission before retrying rather than falling back to manual CLI steps in the UI.

The web service runs as the service user; the repo query is read-only. The intelligence MCP service
is identified from its running `--db` argument. If it is active, its database path cannot be
determined, or it does not stop, the restore fails closed. The old web process is already stopped by
the restart before the new process opens SQLite.

WAL sidecars: a stopped/read-only app can leave valid `coach.db-wal`/`-shm` files behind. The helper
checks `/proc` for holders, fails if any process still holds the database or sidecars, and only
then asks SQLite to checkpoint/truncate the stale sidecars. If they remain, it fails closed. The
`db_transfer` utility itself still refuses a target with sidecars; the web helper never bypasses
that guard without the holder check.

## 4. API endpoints

| Method | Path | Purpose |
|---|---|---|
| `GET` | `/api/database/status` | current pending/restarting state, last restore result, running code schema; no database open |
| `POST` | `/api/database/export` | create the unencrypted DB-only archive and return its download URL/metadata |
| `GET` | `/api/database/exports/<name>` | stream one `coach-db-*.tar.gz` export as an attachment; any other name/path is 404 |
| `POST` | `/api/database/restore` | raw binary (`application/octet-stream`) streaming upload with `Content-Length`; preflight returns a confirmation token |
| `POST` | `/api/database/restore/confirm` | `{token}` -> schedule the restart and restore; 202 or a coded error |
| `POST` | `/api/database/restore/cancel` | `{token}` -> discard an awaiting-confirmation upload; no DB change |

These endpoints follow the rest of the UI's home-network-only, no-authentication model and do not
add iOS API routes. Error payloads use `{error, code, details?}`; schema mismatches include
`details.archive_schema` and `details.code_schema`.

## 5. Manual ODROID acceptance test

Run only with the owner's explicit approval and a verified full backup. Do not use the owner's
production data as a disposable fixture. Verify preconditions first:

```bash
systemctl --no-ask-password is-active strength-coach-web.service strength-intelligence-mcp.service
systemd-run --version   # documents the host tool; systemd-run is not required by this feature
cd "$APP_ROOT"   # host-specific checkout path from private/BUILD-TEST-QUIRKS.md
journalctl -u strength-coach-web.service -n 20 --no-pager
```

Acceptance checklist:

1. Open Settings → Database in the home-network UI (or verify with `curl` that `/api/settings`,
   `/static/settings.js`, `/api/database/status` are served).
2. **Save DB** while the service is live; confirm the archive is under `data/exports/`, mode `0600`,
   and can be listed/inspected by `python tools/db_transfer.py` / `tar -tzf` (manifest, no local
   config). Download it as an attachment.
3. **Restore DB** with that same archive; confirm the UI shows the preflight schema match, the
   explicit confirmation, a restarting/pending state, the service returns, the UI reloads, and
   history/exercise pages still show the restored sessions.
4. Repeat with an archive built from an older/newer code schema (strict mismatch), a non-archive
   file, a tampered archive, an archive containing local config, and a `.tar.gz.gpg` file; each must
   reject before changing the DB/service with a clear message.
5. Confirm a `coach.db.pre-transfer-*` backup was kept and `data/.db-transfer/staging/` plus
   `pending.json` are empty after completion. Confirm the scheduled encrypted full backup and its
   timer/workflow are unchanged.

On the ODROID, check the status file and journal after the attempt; the status file must contain
success/failure, a message, and a timestamp without storing the result in SQLite. If the restore
cannot obtain unit control, it must fail closed and report the missing permission/unit change for
owner approval.

## Related

- [SERVER-MIGRATION.md](SERVER-MIGRATION.md) — moving the server and importing a DB by CLI.
- [BACKGROUND-JOBS.md](BACKGROUND-JOBS.md) — jobs the web process starts after the restore resume.
- [WEB-UI.md](../technical/features/WEB-UI.md) — Settings → Database panel in the UI map.
- [API.md](../technical/reference/API.md) — endpoint reference.
- **Decisions:** [DECISIONS.md](../technical/decisions/DECISIONS.md)
- **Open questions:** [OPEN-QUESTIONS.md](../technical/reference/OPEN-QUESTIONS.md)
- **Roadmap:** [ROADMAP.md](../../ROADMAP.md)

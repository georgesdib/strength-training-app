# SERVER MIGRATION — moving the server to another machine

**Status:** runbook, written 2026-12-24. The receiver is assumed to have a fresh Git checkout of
`strength-training-app`; this procedure supplies what a checkout does not contain. Paths, service
users and hostnames are placeholders. The service installation assumes a systemd Linux
receiver like the current host; the database, configuration and client steps apply elsewhere.

Only **one** copy of the server may be authoritative. The database is the source of truth for
training history, prescriptions, pairings and the server identity. Never run the old and new
hosts as two writers and later expect them to agree.

## 1. What moves and what does not

| Item | Location | How it moves |
|---|---|---|
| SQLite database | `data/coach.db` | `tools/db_transfer.py` archive |
| Git-ignored local overlays | `config/**/*.local.yaml`, `config/llm.local.toml` | Same archive, with `--include-local-config` |
| MCP/intelligence host configuration | e.g. `~/.config/strength-coach/intelligence.v1.yaml` | Copy separately; not in the database archive |
| Systemd units and drop-ins | `/etc/systemd/system/` | Install from `deploy/`, then adapt the paths and service user |
| Environment files and overrides | `.env`, unit `Environment=` lines | Recreate on the receiver; never commit them |
| Explain knowledge index | `data/knowledge-index.sqlite` | Do not move; the web server rebuilds it at startup |
| Virtualenv | `.venv/` | Recreate with `./setup-venv.sh` |
| Raw exports and private notes | `data/raw/`, `private/` | Optional separate encrypted copy; not needed to run the server |
| Client pairings and MCP token digests | Database and `config/intelligence.local.yaml` | Move with the archive; update client addresses if the URL changes |

The full-portfolio backup tool ([scripts/backup_app.py](https://github.com/georgesdib/strength-app/blob/main/scripts/backup_app.py), documented
in the portfolio [BACKUP.md](https://github.com/georgesdib/strength-app/blob/main/docs/operations/BACKUP.md)) can archive the repositories and
databases together. It deliberately excludes secrets such as `config/llm.local.toml` and
`.env`, so those still need separate handling. For a receiver that already has the code,
`db_transfer.py` is the narrower tool.

## 2. Freeze the old server

Stop every writer and every timer that can start one before exporting. The archive is a snapshot;
anything written after it is not in the move.

```bash
sudo systemctl stop strength-coach-web.service strength-intelligence-mcp.service
# Only on a host still running the pre-2026-12-24 release, stop its legacy timers too:
# sudo systemctl stop strength-cardio-link.timer strength-plan-pregeneration.timer \
#   strength-analytics-maintenance.timer
# sudo systemctl stop strength-cardio-link.service strength-plan-pregeneration.service \
#   strength-analytics-maintenance.service
```

Confirm no Strength Coach process is still running
(for example `systemctl list-units 'strength-*' --state=running`). Do this in a quiet training
window; a plan generated or session logged after the export is lost in the move.

## 3. Export the database and local overlays

From the old `strength-training-app` checkout:

```bash
python tools/db_transfer.py export --db data/coach.db --include-local-config
ls -lh data/exports/coach-db-*.tar.gz
```

The archive contains a consistent SQLite snapshot, a manifest with the complete applied-migration
set and checksums, and the git-ignored local overlays. It contains personal health data and, with
`--include-local-config`, the LLM API key. It is not encrypted. Transfer it over SSH or an
encrypted disk and never commit it:

```bash
scp data/exports/coach-db-*.tar.gz NEWHOST:~/incoming/
```

Do not copy `data/coach.db` by hand while services are running; a plain copy can miss committed WAL
contents. `db_transfer.py` uses SQLite's backup API. Keep the old database and archive until the
new host has been verified.

## 4. Prepare the receiver

On the new host, from the checked-out `strength-training-app`:

```bash
git log --oneline -1
git status --short
./setup-venv.sh
```

`setup-venv.sh` requires Python 3.13 or newer and installs the pinned `requirements.lock`. If the
MCP/intelligence service is used, also install its optional extra:

```bash
.venv/bin/python -m pip install --no-deps -e ".[intelligence]"
```

Match the old host's commit or release where possible. The transfer refuses a database whose
migrations the receiver does not know. If the receiver code is newer than the archive, the import
needs `--upgrade`; if it is older, update the checkout first. Migrations are forward-only, so
never edit or delete migration history to force an import.

Set the server timezone. The authoritative training date is the server-local calendar date:

```bash
sudo timedatectl set-timezone Europe/London
```

Run the import and the service as the user that owns the checkout, not as root, so created files
have the right ownership.

## 5. Import the database and local configuration

With the app stopped, dry-run first, then run the real import. On a receiver with no target
database:

```bash
cd APP_ROOT
.venv/bin/python tools/db_transfer.py import \
  --archive ~/incoming/coach-db-*.tar.gz \
  --db data/coach.db \
  --create --force --include-local-config --dry-run

# Repeat without --dry-run once the dry run passes.
.venv/bin/python tools/db_transfer.py import \
  --archive ~/incoming/coach-db-*.tar.gz \
  --db data/coach.db \
  --create --force --include-local-config
```

If the target database already exists, omit `--create` and keep `--force`. The tool backs up an
existing target beside it before replacing it and refuses to import while SQLite WAL side files
are present. If the archive is older than the local code, add `--upgrade`; default import requires
exact matching migrations. Do not use `--upgrade-fill`: that is the narrow target-row merge mode,
not a migration path.

Default import is a **full replacement, not a merge**. Anything already in the receiver database
that is absent from the archive is lost unless it is in the tool's `coach.db.pre-transfer-*`
backup.

## 6. Restore host configuration that Git does not carry

The database archive restores the database and the local overlays under `config/`. Recreate the
rest by hand:

1. **Intelligence/MCP configuration.** Copy the old host's
   `~/.config/strength-coach/intelligence.v1.yaml` to the same effective path, or point
   `STRENGTH_INTELLIGENCE_CONFIG` at the new location. Update `bind_host` and `allowed_hosts`
   when the host address or name changes. The token digests are already in
   `config/intelligence.local.yaml` from the archive; do not put plaintext tokens in the config
   file.
2. **Environment overrides.** Recreate any `.env`, LLM environment variables or unit
   `Environment=` lines from the old host. `config/llm.local.toml` is in the archive.
3. **Reverse proxy, TLS and Tailscale/LAN exposure.** Recreate outside the repository. The web UI
   and MCP endpoint stay on the trusted home network or private tailnet; never expose them
   publicly.
4. **Explain knowledge index.** No migration step is needed. The web server rebuilds it
   incrementally in the background on every startup and marks it ready; the current deployment
   has no separate timer for it. If you need to refresh it without restarting the web service, run:

   ```bash
   .venv/bin/python -m strength_coach.cli intelligence knowledge build
   ```

   After startup, verify its state is `ready`; see §9.
5. **Optional data.** `data/raw/` is only needed to re-run imports, and `private/` is not a
   runtime input. Copy either separately over SSH/encrypted media only if the new host needs it;
   neither belongs in Git or on a shared machine.
6. **Scheduled backups.** If the new host takes over the weekly backup, port the
   home-network-utils timer/update script and rclone setup described in
   [BACKUP.md](https://github.com/georgesdib/strength-app/blob/main/docs/operations/BACKUP.md). Bring the public-key/GnuPG home, not the private
   key. The older host-specific backup paths must not be reused blindly.

## 7. Install the services

On a systemd receiver, the checked-in units under `deploy/` are templates for this host. Their
`User`, `Group`, `WorkingDirectory`, `Environment=HOME/PATH` and `ExecStart` lines hard-code the
current checkout path and service user. Edit every installed copy for the new path and user
before running `systemctl daemon-reload`, or the setup fails looking for the old machine's files.

Install the units that match the old deployment:

```bash
cd APP_ROOT
sudo install -m 0644 deploy/strength-coach-web.service /etc/systemd/system/
```

The analytics, cardio-link and plan pre-generation timers are no longer shipped. Their work runs
inside `strength-coach-web` through the app-owned scheduler; see
[BACKGROUND-JOBS.md](BACKGROUND-JOBS.md). Job due state and leases live in the database, so they
move with the transfer archive.

For the read-only MCP service, use the host installer, which renders the unit with the real
checkout, user and paths:

```bash
sudo deploy/install-intelligence-mcp.sh
```

If the web service should expose the intelligence route, recreate the web drop-in from
[INTELLIGENCE-DEPLOYMENT.md](INTELLIGENCE-DEPLOYMENT.md) §4 so
`STRENGTH_INTELLIGENCE_CONFIG` points at the configuration restored in step 6.

Then reload, start the web service first (it opens the database; migrations run on open if the
import did not already apply them), verify it, and only then start the optional MCP service:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now strength-coach-web.service
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/
sudo systemctl enable --now strength-intelligence-mcp.service
```

If the old deployment did not use a unit, start only what the old host actually ran.

## 8. Cut over clients

If the receiver has the same hostname/IP and port, existing clients can usually keep their
addresses. If any of those change:

- update the server address in the iPhone app; pairings and the server identity live in the
  moved database, but a new address may require re-pairing;
- update MCP clients' URL and ensure the new request Host header is in `allowed_hosts`;
- update any reverse-proxy, Tailscale or local DNS name that clients use.

Do not point some clients at the old host and others at the new one after the new host starts
accepting writes.

## 9. Verify

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8000/
systemctl status strength-coach-web.service --no-pager
journalctl -u strength-coach-web.service -n 50 --no-pager
.venv/bin/python -m strength_coach.cli --db data/coach.db jobs status --json
.venv/bin/python -m strength_coach.cli intelligence knowledge status --json
```

Open the web UI and confirm existing sessions, prescriptions, settings, history and pairings are
present. The knowledge-index status should reach `"state": "ready"` after the background build
finishes. If MCP is deployed, check `journalctl -u strength-intelligence-mcp.service` and make a
successful client call. Confirm the iPhone can load today's plan. The `jobs status` output
should show the analytics and cardio-link jobs with next due times and no quarantine.

## 10. Finish and roll back

Keep the old host stopped and keep its database, the transfer archive and the receiver's
`pre-transfer` backup until verification is complete. Only then disable the old services (and
any legacy timers) and remove the extra archive copies.

If the new host fails before accepting any writes, stop it and restart the old host. If the new
host has already accepted writes, the old database is stale: do not simply switch it back on.
Export the new database with `db_transfer.py` and import that into the old host as a fresh
transfer instead.

Done when the web UI, MCP (if used), iPhone and background jobs all work on the new host, the
knowledge index reports ready, and the old host cannot write or start on boot.

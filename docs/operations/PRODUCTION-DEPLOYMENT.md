# PRODUCTION DEPLOYMENT — DERIVED ANALYTICS AND MCP CUTOVER

Status: executed on the home host on 2026-11-15 for Derived Analytics Milestones A-C, the
renumbered migrations, the C-1 units and the MCP service. The MCP unit was installed with the
host-adapted installer (§8) and is enabled.

> **Superseded in part 2026-12-24.** The derived-analytics maintenance timer and the daily
> plan-pre-generation timer described here were replaced by the in-process background job
> scheduler. Their unit files are no longer shipped from `deploy/`. This page remains the
> historical cutover record for the analytics schema and MCP service; do not install the old
> timer units. See [BACKGROUND-JOBS.md](BACKGROUND-JOBS.md) for the current job lifecycle and
> [SERVER-MIGRATION.md](SERVER-MIGRATION.md) for moving the server.

Host-specific checkout and backup paths are deliberately not repeated in this public document.
Read them from the private backend quirks on the deployment host and export `APP_ROOT` and
`BACKUP_DIR` before running the commands below.

## 1. Scope and decisions

- Release branch: `development` for the derived-analytics cutover. llm-integration was merged into
  it on 2026-11-15 and the feature branch was retired; do not change the branch on the host without
  recording that decision. **From v1.5.0 the host checkout follows `main`** (the released tag), as
  recorded in §9.
- The production database already has migration 0060 (development's plank variants). Analytics are
  0061-0063; do not delete the 0060 row.
- MCP remains read-only. The maintenance worker writes only derived tables and build state.

## 2. Preconditions

- SSH access and sudo for service installation/restart.
- Web checkout: `$APP_ROOT`.
- Verified database backup and a quiet training window.
- Optional intelligence dependencies in the release venv:

    cd "$APP_ROOT"
    .venv/bin/python -m pip install -r requirements.lock
    .venv/bin/python -m pip install --no-deps -e ".[intelligence]"

## 3. Backup (required)

    cd "$APP_ROOT"
    mkdir -p backups
    python3 - <<'PY'
    import sqlite3
    src = sqlite3.connect("file:data/coach.db?mode=ro", uri=True)
    dst = sqlite3.connect("backups/coach-before-analytics-20261114.db")
    src.backup(dst)
    dst.close(); src.close()
    PY
    ls -lh backups/coach-before-analytics-20261114.db

Keep it until the build and a few reads are verified.

## 4. Deploy the code

    cd "$APP_ROOT"
    git fetch --prune
    git checkout <release-branch>
    git pull --ff-only
    .venv/bin/python -m pip install -r requirements.lock
    .venv/bin/python -m pip install --no-deps -e ".[intelligence]"
    git log --oneline -1

If merging into development, do and push that merge from a development checkout first, then deploy
the resulting commit. Never deploy a dirty tree.

## 5. Apply migrations and restart the web service

    sudo systemctl restart strength-coach-web.service
    systemctl status strength-coach-web.service --no-pager
    journalctl -u strength-coach-web.service -n 50 --no-pager

Migrations run on database open. Verify:

    python3 - <<'PY'
    import sqlite3
    c = sqlite3.connect("file:data/coach.db?mode=ro", uri=True)
    print([r[0] for r in c.execute(
        "SELECT version FROM schema_migration WHERE version >= '0060' ORDER BY version")])
    print([r[0] for r in c.execute(
        "SELECT name FROM sqlite_master WHERE type='table' "
        "AND (name LIKE 'analytics%' OR name LIKE 'derived%') ORDER BY name")])
    c.close()
    PY

Expected: 0060, 0061, 0062, 0063 and the analytics/derived tables. If checksum verification fails,
stop and restore the backup; never edit migration history.

## 6. Build derived analytics (first production run)

Run while the web service is idle, ideally stopped:

    cd "$APP_ROOT"
    sudo systemctl stop strength-coach-web.service
    .venv/bin/python -m strength_coach.cli --db data/coach.db analytics build
    sudo systemctl start strength-coach-web.service

Expect minutes on real history; it prints the family state and exits non-zero unless ready. Verify:

    curl -s http://127.0.0.1:8000/api/analytics/status | python3 -m json.tool

The core family must show ready: true, readiness: verified.

## 7. Install the C-1 maintenance worker

Historical only: this timer was replaced by the `analytics.core` scheduler job on
2026-12-24. The unit files and polkit rule no longer exist in `deploy/`.

    sudo apt-get install -y polkitd
    sudo install -m 0644 deploy/strength-analytics-maintenance.service /etc/systemd/system/
    sudo install -m 0644 deploy/strength-analytics-maintenance.timer /etc/systemd/system/
    sudo install -d -m 0750 -o root -g polkitd /etc/polkit-1/rules.d
    sudo install -m 0644 -o root -g polkitd \
        deploy/10-strength-coach-maintenance.rules /etc/polkit-1/rules.d/
    sudo systemctl daemon-reload
    sudo systemctl restart polkit.service
    sudo systemctl enable --now strength-analytics-maintenance.timer
    systemctl list-timers strength-analytics-maintenance.timer
    sudo systemctl start strength-analytics-maintenance.service
    journalctl -u strength-analytics-maintenance.service -n 50 --no-pager

The web unit's optional ExecStartPost runs as the service user. Without the polkit rule it logs
`Access denied` and only the 15-minute timer runs the worker; with the rule it reconciles once
immediately after a restart. The rule permits only the service user, only that one unit and only
the `start` verb.

## 7a. Install the daily plan pre-generation timer

Historical only: the `plan.pregenerate` scheduler job now owns the 02:00 Europe/London
occurrence inside `strength-coach-web`; the systemd units were removed on 2026-12-24.

At 02:00 Europe/London the server ensures today's workout exists for each active phone
pairing (strength-app#5), so the app opens on a ready plan. The timer names the timezone
explicitly and is `Persistent=true`: a missed run catches up at boot later the same London
day, and ensuring is idempotent — a valid plan is kept, never duplicated, and a plan
invalidated by a settings change is not regenerated by the timer. When today falls inside an
active declared break, the pairing is skipped and no workout is queued.

    sudo install -m 0644 deploy/strength-plan-pregeneration.service /etc/systemd/system/
    sudo install -m 0644 deploy/strength-plan-pregeneration.timer /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now strength-plan-pregeneration.timer
    systemctl list-timers strength-plan-pregeneration.timer
    sudo systemctl start strength-plan-pregeneration.service
    journalctl -u strength-plan-pregeneration.service -n 50 --no-pager

The manual run prints one line per pairing (`created`, `kept` or `skipped` with the reason);
a pairing on a declared break is skipped, as is a pairing that needs an illness,
scheduled-deload or drop decision (never answered for the athlete). To roll back,
`sudo systemctl disable --now strength-plan-pregeneration.timer`;
the app returns to requesting a plan on open, and issued-plan rows are untouched.

## 8. Enable the MCP service

The repository unit targets /opt/strength-training-app and user strength-intel. On this host the
checkout is `$APP_ROOT`; `sudo deploy/install-intelligence-mcp.sh` renders the
unit with the real paths, checks the preconditions, stops a manual listener and installs it. The
manual steps below remain the reference for a dedicated-user deployment.

1. Enable intelligence in the service config (enabled: true); set bind_host/allowed_hosts for the
   trusted network. Loopback-only is the safe default.
2. Create a token once, where the unit expects it:

    sudo -u <service-user> $APP_ROOT/.venv/bin/strength-coach       intelligence token create --label "Claude Desktop"       --tokens /etc/strength-coach/intelligence.local.yaml

3. Install and start:

    sudo install -m 0644 deploy/strength-intelligence-mcp.service /etc/systemd/system/
    sudo systemctl daemon-reload
    sudo systemctl enable --now strength-intelligence-mcp.service
    systemctl status strength-intelligence-mcp.service --no-pager

4. Smoke-test through the real transport, token only in the environment:

    cd "$APP_ROOT"
    STRENGTH_MCP_TOKEN=... .venv/bin/python tools/intelligence_benchmark.py       --mode http --url http://127.0.0.1:8765/mcp --db data/coach.db --runs 5 --warmup 1

Do not put the token on the command line or in shell history.

## 9. Verification checklist

- web service active; UI, history and progress pages work.
- 0060-0063 recorded; analytics/derived tables exist.
- core family ready: true, readiness: verified.
- C-1 timer active; one manual run succeeded and reports ready.
- Plan pre-generation timer active with next elapse 02:00 Europe/London; one manual run
  reports `created`/`kept`/`skipped` per pairing and the app shows the plan without asking.
- MCP tools/list returns 11 tools; slow tools are callable.
- iOS/backend compatibility: bootstrap capabilities include `intelligence_read`; the app hides
  the Weekly review entry on an older server (capability absent). The weekly-review route returns
  200 with the envelope, and a stale app build still works because the field is additive.
- One fast and one slow tool return valid envelopes.
- MCP performs no source writes; worker writes only derived/build tables.
- Post-deployment HTTP benchmark recorded before drawing performance conclusions.

## 10. Rollback

- Disable MCP and C-1:
    sudo systemctl disable --now strength-intelligence-mcp.service strength-analytics-maintenance.timer
- Revert the checkout to the previous commit and restart the web service.
- Migrations are forward-only. If migration fails, stop the web service and restore the step-3
  backup; never delete migration rows or edit migration files.
- Derived tables are disposable and can be rebuilt with analytics build; source data is untouched.
- Partial failure: if the web service will not start after migrations, restore the step-3 backup
  and keep the old checkout; migrations are forward-only, so do not delete rows to "fix" a number.
  If the MCP unit installs but fails its smoke test, disable only that unit and keep the web
  service; intelligence is additive and its failure must not block training.
- If the timer was installed but the first analytics build failed, disable the timer, fix or
  report the build error, and leave consumers on their on-demand fallback.

## 11. Measured expectations and limitations

After the T-3 first pass, real MCP HTTP p95 on a copied production database was: overview 672 ms,
programme 278 ms, readiness 377 ms, session details 5,684 ms; fast tools 45-189 ms. Session details
is the only very_slow tool; its optional follow-up T-3a was closed as not needed on 2026-11-29 and
the figure is accepted within the 7 s budget. These are 2026-11-14 measurements, not guarantees;
re-run the HTTP benchmark after deployment.

C-1 is installed and active: the timer last ran successfully on 2026-11-15 08:15 and the web unit
carries the `ExecStartPost` hook. The MCP service is installed, enabled and active from the same
checkout (all ten capabilities over Streamable HTTP); `deploy/install-intelligence-mcp.sh` renders
the host-adapted unit and is the repeatable path for this host.

## 9. v1.5.0 release cutover (2026-11-15)

The intelligence workstream ships as v1.5.0 from `main`. The host checkout moves from
`development` to `main` for the first time; that branch decision is recorded here.

    cd "$APP_ROOT"
    mkdir -p backups
    .venv/bin/python - <<'PY'
    import sqlite3
    src = sqlite3.connect("file:data/coach.db?mode=ro", uri=True)
    dst = sqlite3.connect("backups/coach-before-v1.5-20261115.db")
    src.backup(dst); dst.close(); src.close()
    PY
    git fetch --prune
    git switch main
    git pull --ff-only
    .venv/bin/python -m pip install -r requirements.lock
    .venv/bin/python -m pip install --no-deps -e ".[intelligence]"
    git describe --tags --exact-match   # must print v1.5.0

    sudo systemctl restart strength-coach-web.service strength-intelligence-mcp.service
    systemctl is-active strength-coach-web.service strength-intelligence-mcp.service
    curl -s http://127.0.0.1:8000/api/analytics/status | python3 -m json.tool | head

No migration is expected: the production database is already at 0063, the release adds none.
Rollback: `git switch development` (or check out `d267a77`), reinstall, restart the same two
services; the database is untouched, and the backup above is the safety copy.

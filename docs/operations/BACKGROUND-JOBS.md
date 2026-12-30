# BACKGROUND JOBS — app-owned scheduler

**Status:** implemented 2026-12-24. Replaces the three Strength Coach systemd timers for
derived-analytics maintenance, cardio linking and daily plan pre-generation. The host-level
weekly backup/update (`dsh-update.timer`) is not an app job and stays under systemd.

## What runs

One in-process scheduler thread starts with `strength-coach-web` (in the `serve` entry
point, alongside the knowledge-index refresh). It consumes the `scheduled_job` table created
by migration `0100_background_jobs.sql`. The table is operational state only: it holds no
training data, is safe to clear, and can be inspected without starting work. Migration
`0101_scheduler_settings.sql` stores optional per-job daily wall-clock overrides in
`scheduler_setting`; absent rows use the defaults below. Migration
`0103_scheduler_enabled.sql` adds the per-row `enabled` switch (default 1, so absent
rows are enabled). Migration `0104_deload_cache_warm_job.sql` seeds the fourth job,
`deload.cache_warm`.

| Job | Primary trigger | Safety pass | Work |
|---|---|---|---|
| `analytics.core` | Every source mutation (via the analytics revision row) and dependency change | Daily, default 03:15 Europe/London (configurable) | One bounded `derived_core.build` batch; readers fall back to on-demand when the family is not verified |
| `cardio.link` | New external workout, visibility change, and session mutations (via the analytics revision hook) | Daily, default 03:30 Europe/London (configurable) | Idempotent `evaluate` / `write_links` pass; per-workout backoff is preserved |
| `plan.pregenerate` | Calendar only | Daily, default 02:00 Europe/London (configurable, must be at least one hour before 22:00), with same-day catch-up | `ensure_todays_plans` queues today's plan per active pairing and wakes the iOS plan dispatcher |
| `deload.cache_warm` | Calendar only | Daily, default 01:30 Europe/London (configurable), half an hour before plan pre-generation, with same-day catch-up | Flag-on, derives today's narrow deload-only document through the warm Rust daemon so the programme header's deload state is already in the input-hash cache; flag-off, a no-op success |

The scheduler is a second background thread; the existing iOS plan dispatcher remains the
consumer of `ios_issued_plan` and is not replaced. Both threads share the server's CPU-job
semaphore. A CPU-heavy turn is skipped when the slot is busy, so the cheap pre-generation
enqueue can still run.

## Due state and guarantees

Each job row carries:

- `calendar_at`: the next calendar/safety occurrence;
- `pending_at` and `pending_seq`: an event trigger (or handler follow-up), coalesced to the
  earliest time and counted so a completion cannot discard a trigger that arrived during the
  run;
- `retry_at`, `attempt_count`, `quarantine`: bounded job-level retry state;
- lease owner/expiry and last start/finish/success/error fields for diagnosis.

A trigger is written in the same transaction as the source write. The worker claims a due
row with a guarded update and a lease, so overlapping processes cannot both take it. A crash
leaves the pending/calendar state in place; the lease expires and the next scheduler run
reclaims it. A first run after upgrade, or any row with no calendar yet, is due immediately.
Daily times are London wall-clock; a 01:xx setting is accepted. On the spring-forward day it
fires once at the shifted valid instant (for example 01:30 becomes 02:30 local), and on the
autumn fold at the first occurrence.

The **Administration → Scheduler** page shows the four jobs, their triggers and next/last
run state. Each job has a daily Europe/London time; saving it stores `scheduler_setting` and
moves that job's `calendar_at` to the next occurrence of the new time, without touching a
pending event trigger. Plan pre-generation must be at least one hour before 22:00 London so
today's plan is ready before the evening floor. A saved time that is invalid or no longer
allowed is logged and ignored on read, falling back to the job's default. **Run now** is
refused while a worker holds the live lease; otherwise it clears the job's retry/quarantine
gate (and the matching domain backoff) and marks it pending immediately. It does not move the
daily calendar. A queued trigger during an active run is preserved through `pending_seq`.

Each job also has an **Enable** / **Disable** switch. Disabling is a confirmed action in the
UI and stops automatic runs: the worker skips the job's calendar and event triggers while
the flag is off, and **Run now** is refused until it is enabled again. The saved daily time,
pending trigger and overdue calendar are deliberately kept, so enabling runs any overdue
or queued work promptly. The CLI mirrors this with `jobs disable <job_key>`,
`jobs enable <job_key>`, and an `enabled` field in `jobs status`.

The old systemd timer files are no longer shipped. Analytics and cardio linking are
incremental, and their domain-specific backoff/quarantine state remains authoritative; the
job row adds only wake-up, lease and follow-up scheduling.

## Running and inspecting

The scheduler starts automatically with the web service; no separate unit is installed. Use
the CLI for status or to clear an operator-blocked job:

```bash
strength-coach --db data/coach.db jobs status
strength-coach --db data/coach.db jobs status --json
strength-coach --db data/coach.db jobs retry analytics.core
strength-coach --db data/coach.db jobs disable analytics.core
strength-coach --db data/coach.db jobs enable analytics.core
```

`jobs retry` refuses while the job's lease is active, like the API run action. Otherwise it
clears the scheduler job's quarantine/backoff, clears the matching domain retry state (the
core analytics family or cardio per-workout attempts), and marks the job due now.
The manual commands remain available for diagnosis and one-off repairs:

```bash
strength-coach --db data/coach.db analytics build
.venv/bin/python tools/cardio_link.py --db data/coach.db --dry-run
strength-coach --db data/coach.db ios pregenerate
```

On a normal web start, the scheduler triggers analytics once (preserving the former
web-restart maintenance hook), ensures all calendars, and catches up any due or pending
work. Check `systemctl status strength-coach-web` and
`journalctl -u strength-coach-web` for startup or job errors. The existing
`/api/analytics/status` endpoint still reports the derived-family build state.

The 02:00 job targets only the current Europe/London date; if the server was down, a later
start runs it once for that day. A pairing that needs the athlete's illness/deload/drop
decision is skipped and reported, never answered by the job.

The 01:30 `deload.cache_warm` job likewise targets only the current Europe/London date.
Flag-on it derives exactly the narrow deload-only document the programme header derives
(never the full prescription document) and caches the result by hash of the exact
document bytes, so it populates the cache only for the current input: any symptom,
history, profile, settings, config or date change afterwards builds a different
document, misses the cache and re-derives — a warmed result is never served stale.
Flag-off it is a no-op success: no daemon is spawned and no Python derivation runs.
Flag-on a warm failure (missing/stale binary, daemon crash or timeout after its one
restart, core rejection) is recorded on the job row with the usual bounded
backoff/quarantine; the scheduler loop and the 02:00 pre-generation carry on, and the
header itself still fails clear on demand — there is no Python or one-shot-CLI
fallback. On the spring-forward day 01:30 London does not exist, so the warm fires
once at the shifted instant (02:30 local), after that day's pre-generation; the header
then derives on demand as usual. Like pre-generation it does not take the CPU slot, so
a CPU-heavy analytics/cardio turn cannot make it miss its slot. See `rust/README.md`
("Read-only deload daemon").

## Cutover from the old timers on an existing host

Retire the old units in the same deployment that installs the scheduler; do not leave both
enabled. On the current host (adjust the checkout path if different):

```bash
sudo systemctl disable --now strength-analytics-maintenance.timer \
  strength-cardio-link.timer strength-plan-pregeneration.timer
sudo systemctl stop strength-analytics-maintenance.service \
  strength-cardio-link.service strength-plan-pregeneration.service
sudo rm -f /etc/systemd/system/strength-analytics-maintenance.service \
  /etc/systemd/system/strength-analytics-maintenance.timer \
  /etc/systemd/system/strength-cardio-link.service \
  /etc/systemd/system/strength-cardio-link.timer \
  /etc/systemd/system/strength-plan-pregeneration.service \
  /etc/systemd/system/strength-plan-pregeneration.timer \
  /etc/polkit-1/rules.d/10-strength-coach-maintenance.rules
sudo systemctl daemon-reload
# Replace the web unit if its ExecStartPost is still present, then restart:
sudo systemctl restart strength-coach-web.service
strength-coach --db data/coach.db jobs status
```

The new web unit in `deploy/strength-coach-web.service` has no analytics `ExecStartPost`;
if a local copy differs, update its `User`, paths and `ExecStart` for the host. The scheduler
starts with the web service after the restart. Roll back by restoring the previous release
and its units; stopping the new job rows is not enough if the old timers are not restored.

## Related

- [SERVER-MIGRATION.md](SERVER-MIGRATION.md) for moving the host and its services.
- [PRODUCTION-DEPLOYMENT.md](PRODUCTION-DEPLOYMENT.md) and
  [INTELLIGENCE-DEPLOYMENT.md](INTELLIGENCE-DEPLOYMENT.md) — earlier deployment records whose
  maintenance-timer sections are superseded by this scheduler.
- [DERIVED-ANALYTICS-ARCHITECTURE.md](../design/DERIVED-ANALYTICS-ARCHITECTURE.md) — the
  analytics cache this job builds.
- **Decisions:** [DECISIONS.md](../technical/decisions/DECISIONS.md)
- **Open questions:** [OPEN-QUESTIONS.md](../technical/reference/OPEN-QUESTIONS.md)
- **Roadmap:** [ROADMAP.md](../../ROADMAP.md)

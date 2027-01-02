# Agent workflows — strength-training-app

Detailed procedures for working in the Python server. The lean entry point is
`../AGENTS.md`; workspace-wide rules are in `../../AGENTS.md`.

## 1. Orientation

This is a local-first strength-coaching tool with a fixed methodology. The server
computes (the Rust resolver core when `rust_resolver.enabled` is on, Python when it is off);
the LLM explains. If the LLM is unavailable, the system still emits a safe, valid
prescription. The server is authoritative for prescriptions, loads, sets,
progression and scoring.

Read only what the task needs:
- `ROADMAP.md` — open work and next actions only. Completed history is in `docs/archive/ROADMAP-DONE.md` and retired/decided-against work is in `docs/archive/ROADMAP-RETIRED.md`; read the archives only for an audit or a past-deliverable question.
- `docs/technical/decisions/DECISIONS-CURRENT.md` — current invariant decisions (generated). `DECISIONS.md` is the append-only full record, including superseded and withdrawn decisions; config values quoted in old rows are historical, not constraints. The recording bar and do-not-record list are in the log header.
- `docs/technical/reference/OPEN-QUESTIONS-CURRENT.md` — current ambiguities and defaults; `OPEN-QUESTIONS.md` is the full register including closed questions.
- `docs/technical/reference/LIMITATIONS-CURRENT.md` — current limitations; `LIMITATIONS-REGISTER.md` is the full register including closed and retired items.
- `docs/technical/architecture/DATA-MODEL.md` — canonical schema.
- `docs/technical/reference/API.md` — HTTP contracts.
- `docs/README.md` and `docs/manifest.yaml` — public documentation index and metadata.

Keep CI workflow files aligned with main. Main is integration; development is where work
happens.

## 2. Domain rules agents must not undo

### Non-negotiable invariants

1. The constitution (docs/technical/reference/RULES-FORMAT.md, config/rules/) is the source of truth.
2. The LLM never does arithmetic; every prescription number comes from the server resolver (Rust core flag-on, Python flag-off).
3. The policy engine may veto/downgrade the LLM; the reverse is forbidden.
4. 0 is column-specific; never apply a global sentinel rule.
5. Unknown thresholds go in config as an ASSUMPTION, never invented science.
6. Prescriptions, critiques, calibrations and rule versions are append-only.
7. Never deduplicate repeated training rows.
8. Unknown exercise names are resolved or reported, never silently dropped.
9. Non-obvious decisions get a one-line domain-reason comment.
10. Goals, injuries and preferences are stored athlete state, not prompt text.
11. Empty/incomplete input produces unknown, never pass.
12. Never commit personal data; data/ and private/ are git-ignored.

### Sentinel rules

| Column | 0 means | Handling |
|---|---|---|
| Avg_velocity, Avg_power, Avg_rom, TUT | device not used | sentinel to NaN |
| Weight_Used | unweighted bodyweight | valid; preserve |
| RIR | true failure | valid; preserve; RIR 6 = warm-up |

Never reuse dates.NULL_DATE_TOKENS for numeric columns; it contains 0 and would erase
genuine RIR 0 observations.

### Exercise identity

- Resolve every raw name through utils.exercises; never branch on a raw log string.
- Preserve DEC-TRAPBAR-02 (date-scoped competition deadlift identity).
- Back extension and hyperextension share history; prefer back_extension when prescribing.
- RIR 6 is a warm-up, excluded from working volume/e1RM adjustment but preserved.
- Bodyweight progression acts on added load; total mass is used only for e1RM.
- Trap-bar RIR uses the default window; the empty override map is intentional.
- Effort window is RIR 0–4 with a 2–3 target; RIR 0 is legal but discouraged and never targeted (`DEC-RIR-06`).
- Adding an exercise is YAML, not Python. New properties need schema/docs updates.

## 3. Code layout

Import direction points down:
utils ← domain ← ingest/store ← features ← rules/prescribe/critique ← agents/eval.

- Shared computation belongs in utils (pure) or domain (domain arithmetic), never re-implemented.
- Config, not code: taxonomy, templates, rules, thresholds, rep ranges, load increments.
- Prefer small pure functions with explicit inputs; no global mutable state.
- Type-hint public functions and write type-safe code where practical (see AGENTS.md "Typing"); docstrings explain why.
- Python 3.13+; use from __future__ import annotations.
- No new dependency without a reason.

## 4. Tests and definition of done

Use the lanes; do not memorise pytest flags.

    ./check.sh                 # fast lane: ruff + the tests mapped from the files changed vs HEAD
    ./check.sh --files strength_coach/features/demands.py
    ./check.sh lint            # ruff on changed files only
    ./check.sh docs            # regenerate generated doc blocks, then run the docs tests
    ./check.sh full            # exactly what CI runs: ruff + typing + deprecation audit + CI markers
                               #   + ios-workflow ignore
    ./check.sh typing          # Pyright standard on the whole strength_coach package
    ./check.sh typing --deep   # release-time typing audit for the whole strength_coach package (library source types)
    ./check.sh deprecations --deep  # release-time audit: also analyze library source types
    ./check.sh install-hook    # optional pre-push hook that runs the fast lane

`make check|full|docs|lint` is the same thing where GNU make exists (`check.sh` exists because
make is absent on the ODROID image).
`make typing` runs the per-package standard audit; `make typing-deep` and `make deprecations` run the deep release-time audits.

**Policy.** While editing and before a push, run `./check.sh`: it maps a changed path to the
tests that cover it, so it is seconds, not minutes. `./check.sh full` is CI's blocking selection
and is **not required before a push**. Run it when a change is broad enough that the mapped tests
may miss something: CI only runs on `main`, so a `development` push has no second opinion.
Never loop the full selection and never use it to "see if things still pass" after a docs edit;
`./check.sh` or `./check.sh docs` is the correct lane. The wide run is minutes, not seconds
(measured below), which is why it is a deliberate choice, not a habit. If a whole lane is needed, run it once as a managed background job and read the result
once (see *Waiting for long suites*).

`regression` is part of the default lane since 2026-11-22: the four tests are cheap and encode
invariants that caught real bugs. `integration` and `slow` stay opt-in (release work or an
explicit request):

    .venv/bin/python -m pytest -m "integration or slow" --dist loadfile

`golden` tests are not excluded by the default markers; they pin user-facing order and output.

A change is done when:
1. Relevant tests pass.
2. Measured-fact changes still match private/docs/EVIDENCE.md, or both are updated.
3. Config changes carry a domain reason.
4. Judgement calls are recorded as assumptions/open questions.
5. Documentation checks pass when docs change.
6. Multi-statement writes use strength_coach.store.db.transaction.
7. Web handlers use data-action plus delegation, never dynamic inline handlers.
8. Dates use formatLocalDate/today, never UTC slices for machine defaults.
9. Unexpected web errors return a generic 500 and are logged; expected 400/404/409 stay useful.
10. Request bodies respect MAX_BODY_BYTES; never read an unbounded Content-Length.
11. ruff check, the pyright typing audit and the pyright deprecation audit pass; line
    length 110; no new per-file ignore without a reason.

Tests assert contracts, not incidental order. Golden fixtures pin full item order only
because the prescription is user-facing. If a test fails only because an unrelated item
moved, the test is too literal. Integration tests that import real exports are marked and
must not run in the fast lane; synthesise public test data.

### Parallel runs and order-dependent failures

`tests/test_ios_workflow.py` starts real HTTP servers and polls asynchronous plan requests, so under
xdist it can time out different tests on different runs; the whole file passes serially. The
blocking CI lane excludes it (`--ignore=tests/test_ios_workflow.py`) and it is run manually with
`pytest tests/test_ios_workflow.py -o addopts=""`. Three smaller suites import its fixtures and
remain in the blocking lane. Do not add the file back to the blocking lane without making its
concurrency deterministic.

### Waiting for long suites

Do not poll a running suite in short increments. Estimate from collected count/recent runs,
start it as a managed background job, wait once near that estimate, then inspect once.
Report the final summary.

### Measured suite duration

Measured 2026-11-10 on the **iMac coding host** (Intel Core i5-6500, 4 cores, 8 GB RAM,
macOS 12.7.6, Python 3.14.8, pytest 9.2.0, xdist `-n auto`):

| Command | Result | Test time | Wall time |
|---|---|---:|---:|
| `.venv/bin/python -m pytest` (default suite) | 1706 passed | 104.6 s | ~105 s |
| `.venv/bin/python -m pytest -m ""` (all layers) | 1747 passed | 107.0 s | ~108 s |

Measured 2026-11-22 on the backend host this task ran on, after the lanes landed (xdist
`-n auto`):

| Command | Result | Wall time |
|---|---|---:|
| `./check.sh full` (CI selection, with CI's `test_ios_workflow.py` ignore) | 2401 passed, 1 skipped | 367 s |
| default selection (includes `test_ios_workflow.py`) | 2474 collected | ~11 min observed on the same host |

The fast lane runs only the files mapped from the change and takes seconds; it has no stable
timing to record because the mapped set follows the edit.

The 2026-11-10 iMac figures above still describe that host, and they say nothing about the
ODROID-C4, which hosts both the backend development server and backend main server and is
the benchmarking host. Keep those server contexts distinct when choosing an endpoint or
interpreting results. Resolver-build timings in [`PERFORMANCE-PROFILE.md`](../technical/architecture/PERFORMANCE-PROFILE.md)
were measured on ODROID hardware and remain the reference for those measurements. Re-measure
when the suite grows materially.

## 5. Documentation governance

- docs/manifest.yaml is authoritative for public document metadata.
- Current public guidance lives in docs/ and gets a manifest entry.
- Internal design specs live in docs/design/ (maintainer audience).
- Completed plans/audits move to docs/archive/ and get a row in its README.
- Link to the canonical explanation; do not maintain duplicate descriptions.
- Never add private/ to the manifest, viewer or a public index.
- docs/README.md is the human index; docs/manifest.yaml is the machine index.
- tests/test_docs_manifest.py and tests/test_docs_consistency.py enforce coverage, links,
  DEC/LIM references and the public/private boundary.
- The iOS client plan, iPhone user guide and device acceptance live in the sibling StrengthApp repository; do not add client-owned documents here. Shared iOS server/client contracts are canonical in the portfolio `docs/contracts/`; the `docs/design/IOS-*-CONTRACT.md` files here are compatibility pointers only. Link across repositories with absolute GitHub URLs; the portfolio placement policy is
  [docs/DOCUMENTATION.md](https://github.com/georgesdib/strength-app/blob/main/docs/DOCUMENTATION.md).

Do not duplicate the full docs map here. The manifest and docs/README.md are the source.

## 6. CLI/UI parity

Everything built in the CLI should also be available in the local web UI where practicable,
in the same change. The UI calls the same core function as the CLI, never re-implements it.

If a capability cannot reasonably live in the UI (interactive prompt, destructive migration, host-level operation), record the exception in docs/technical/features/WEB-UI.md and ROADMAP.md rather than leaving it silently missing.

The in-browser terminal was removed (DEC-WEB-02). Do not reintroduce a state-changing
browser command runner without authentication.

Standing permission: restart the local web process when code changes make it stale, without
asking first. Restart it the same way it was started (same DB/bind/port, detached), then
verify:
- GET / returns 200.
- POST /api/programme returns 200.
- The served HTML no longer contains removed pages.

Config-only edits do not need a restart; any change under strength_coach/ does.

## 7. Ask before changing

- Adding a hard rule.
- Changing a threshold that affects a prescription.
- Interpreting an ambiguous rule; add it to `OPEN-QUESTIONS.md`.
- Phase status changes; update `ROADMAP.md` in the same commit, and move completed or retired items to `docs/archive/ROADMAP-DONE.md` or `docs/archive/ROADMAP-RETIRED.md`.
- Fixing data that looks wrong: flag/quarantine, never silently delete.

State the ambiguity, options and recommendation, then wait.

## 8. Migrations

See `AGENT-MIGRATIONS.md` for schema, append-only, transaction, preservation and test rules.
See `AGENT-DEBUGGING.md` for logs, failure triage and data quarantine.

# ROADMAP

The resume point for this project. If you are picking this up cold — human or agent — read
this file first, then [`AGENTS.md`](AGENTS.md) for the rules of the codebase.

**This file is forward-looking only.** Completed work lives in
[`ROADMAP-DONE.md`](docs/archive/ROADMAP-DONE.md); work that was retired or decided against lives in
[`ROADMAP-RETIRED.md`](docs/archive/ROADMAP-RETIRED.md). Do not add completed or retired material here.

Last updated: 2026-12-25 · forward work only. The v1.x releases, the resolver structure
WP0–WP9, the read-only Training Intelligence layer, AFC-2–AFC-4 and the closed Phase 5A
validation are recorded in [`ROADMAP-DONE.md`](docs/archive/ROADMAP-DONE.md); withdrawn or retired work,
including Phase 5B, is in [`ROADMAP-RETIRED.md`](docs/archive/ROADMAP-RETIRED.md).

---

## 1. How to resume

    cd strength-training-app
    .venv/bin/python -m pytest            # default suite
    .venv/bin/python tools/profile_data.py   # data profile (needs data/raw/)
    .venv/bin/python tools/baseline.py       # strength baseline

Then read, in order:

1. [`USER-GUIDE.md`](USER-GUIDE.md) — how to use what exists
2. **this file** — what is open and what is next
3. [`docs/technical/decisions/DECISIONS-CURRENT.md`](docs/technical/decisions/DECISIONS-CURRENT.md) — current decisions that are expensive to reverse; [`DECISIONS.md`](docs/technical/decisions/DECISIONS.md) is the append-only full log
4. [`docs/technical/reference/OPEN-QUESTIONS-CURRENT.md`](docs/technical/reference/OPEN-QUESTIONS-CURRENT.md) — current ambiguities and defaults; [`OPEN-QUESTIONS.md`](docs/technical/reference/OPEN-QUESTIONS.md) is the full register
5. [`ROADMAP-DONE.md`](docs/archive/ROADMAP-DONE.md) — delivered history (audit only, not a default read)
6. [`ROADMAP-RETIRED.md`](docs/archive/ROADMAP-RETIRED.md) — retired/decided-against work (audit only)
7. [`docs/technical/reference/V0-SCOPE.md`](docs/technical/reference/V0-SCOPE.md) — the agreed scope and its exclusions
8. [`AGENTS.md`](AGENTS.md) — invariants, layering, definition of done

**Resume rule:** update the status table in the same commit as any phase change. Completed
items move to `ROADMAP-DONE.md`; retired or decided-against items move to
`ROADMAP-RETIRED.md`; neither stays in this file. If the table disagrees with the code, the
table is wrong — fix it before adding features.

## 2. Status

Only open and future work is listed. Released versions and completed phases are in
[`ROADMAP-DONE.md`](docs/archive/ROADMAP-DONE.md).

| # | Work | Status | Gate / next action | Where |
|---|---|---|---|---|
| — | Weakness/injury-targeted selection | **gated; earliest after v1.3 / ~April 2027** | `DEC-SELECT-05`; no implementation now | §4.20.3 |
| — | AFC-5 evidence-gated prescription adaptation | **5a pre-registration draft; rolling-gate monitor implemented; approval pending; not run; 5b/5c gated** | owner approval at first trigger; separate decision and evidence for 5b/5c | §4.33a |

## 3. Completed and retired archives

Completed v0.1–v1.x work — including every released version, the resolver structure WP0–WP9,
the read-only Training Intelligence layer, AFC-2–AFC-4, the closed Phase 5A validation and the
delivered cardio/longevity work — is recorded in [`ROADMAP-DONE.md`](docs/archive/ROADMAP-DONE.md). Work that
was retired, withdrawn or explicitly decided against, including Phase 5B, is recorded with its
reason in [`ROADMAP-RETIRED.md`](docs/archive/ROADMAP-RETIRED.md). Both are audit records, not a default read.

## 4. Forward work (open items)

### 4.19 Open next actions

| priority | action | status |
|---|---|---|
| P1 | Record **≥3 measured tests per main lift** so `MOD-E1RM-001` can calibrate the formula (the bias question is data-starved, not mechanism-starved) | **next** — `e1rm tests-needed` reports counted tests per main lift against the gate (the Athlete page shows the same table); `e1rm calibrate` shows the ratio and CI; record from the Athlete page, an Exercises row or the post-workout panel |
| P2 | Weakness/injury-targeted selection | deferred to after v1.3 / ~April 2027; gates in §4.20.3 and `DEC-SELECT-05` |
| P3 | Complete the web editor for the judgmental exercise-catalogue source (`config/catalogue.v1.yaml`: new candidate pools, slot mappings, comparability pairs, catalogue exceptions and inference membership) | **partly delivered; remaining scope unscheduled** — the shared add/edit service and Exercises dialog now cover tax ordinals, one existing pool/position and the load-basis group for new and existing exercises; the CLI covers repeatable pools and inference lists on add. Multi-pool membership editing, new pools, slot mappings, comparability pairs, exception editing, inference editing for existing exercises and a CLI edit command still need code |

**Standing validation gate:** no model enters a frozen prospective period until it beats the
fixed/persistence baseline in a retrospective walk-forward; the current continuity and fatigue
candidates failed and remain fixed or shadow-only. A prospective run is 8–12 weeks / 24–36
sessions with no retuning and no load effect.

Completed actions that used to sit in this table are recorded in
[`ROADMAP-DONE.md`](docs/archive/ROADMAP-DONE.md) under §4.19.

### 4.20 Weakness/injury targeting — open item

The review, parent-variant closure and open-decision register are in
ROADMAP-RETIRED.md §4.20. The only live piece is the test plan below.

#### 4.20.3 Weakness targeting test plan  (plan only; unscheduled)

[WEAKNESS-TARGETING-PLAN.md](docs/plans/WEAKNESS-TARGETING-PLAN.md) defines the full test:

1. **Data:** 12 sessions for the target lift across 12 weeks, with snapshots, RIR and symptoms.
2. **Definition:** own-lift recent baseline minus current trend, with a pre-registered noise-aware
   threshold; never a parent-variant ratio or population norm.
3. **Retrospective screen:** fixed selection vs the targeting rule on the same chronological
   dates; screening only, not causal proof.
4. **N-of-1:** opt-in alternating fixed/targeted blocks, at least three pairs or report unknown,
   with stop rules for symptoms and guardrail lifts.
5. **Decision:** keep fixed, display-only, or bounded opt-in targeting after the N-of-1 result.
   Injury targeting stays unscheduled; injury remains exclusion/penalty/ceiling only.

No implementation, no automatic substitution and no load effect follows from this plan.

### 4.33a AFC-5 — evidence-gated prescription adaptation  (scoped 2026-11-13; docs only; 5a draft pending rolling-gate trigger; 5b/5c gated)

AFC-5 is the only remaining AFC phase: it would adapt prescriptions from AFC evidence, only
after a separate decision and a prospective result. It has no code or schema. The AFC-5a
pre-registration is a draft that defines a read-only rolling 12-week count-only gate, surfaced in
the Today page web UI follow-up section. The monitor is implemented in the server and Today web
UI; it shows only gate counts and exclusions. Owner approval is deferred until that gate is first
met, and the analysis has not been run. The earlier fixed-window check remains historical. 5b/5c
still require separate approval and evidence. It does not block or reopen AFC-2 to AFC-4. The
second cut of AFC-3 — stagnation and "improving performance with stable effort" — is deferred
into AFC-5 (`DEC-AFC-07`).

The delivered AFC-2, AFC-2i, AFC-3 and AFC-4 record is in
[`ROADMAP-DONE.md`](docs/archive/ROADMAP-DONE.md) §4.33; the canonical plan is the
[AFC plan](https://github.com/georgesdib/strength-app/blob/main/docs/plans/AFC.md).

## 5. Known gaps and risks

This section keeps **no list**. Every accepted limitation is registered with an id, a status and
a "revisit when" in [`docs/technical/reference/LIMITATIONS-REGISTER.md`](docs/technical/reference/LIMITATIONS-REGISTER.md); forward-looking
work lives in §4.19 and the open items in §4.33a. The table that used to sit here was folded into
that register on 2026-10-26 — `LIM-45`–`LIM-49` are its new rows, and the rest already existed
(`LIM-07`/`LIM-10` duration and timestamps, `LIM-14` spinal cost, `LIM-24`/`LIM-43` e1RM bias).
Two rows that described *planned work* were not limitations and did not move: calibration
comparability is tracked in ROADMAP-RETIRED.md §4.14, and the cardio impulse (ROADMAP-RETIRED.md §4.13a A2/A3) was retired on 2026-11-18
(`DEC-LONGEVITY-03`).

## 6. Idea backlog (not approved, not scheduled)

Recorded so genuinely open ideas are not lost; these are explicitly **not** commitments.
Delivered and rejected ideas are recorded in `ROADMAP-DONE.md` and `ROADMAP-RETIRED.md`.

No idea is currently recorded. The personalised volume-response model was closed as a controller
and moved to [`ROADMAP-RETIRED.md`](docs/archive/ROADMAP-RETIRED.md); AFC-5 is a gated phase in §4.33a, not
a backlog item.

## 7. How to change this roadmap

- Phase status changes go in the table, in the same commit as the work.
- New phases get a number and an acceptance criterion before any code is written.
- **Completed work moves to [`ROADMAP-DONE.md`](docs/archive/ROADMAP-DONE.md); retired or
  decided-against work moves to [`ROADMAP-RETIRED.md`](docs/archive/ROADMAP-RETIRED.md). This file must
  stay forward-looking.**
- Anything that changes a rule, a threshold that affects a load, or a recorded decision must
  also append to [`docs/technical/decisions/DECISIONS.md`](docs/technical/decisions/DECISIONS.md).
- Personal goals, injuries and preferences are **not** recorded here — this repository is
  public. They live in the git-ignored `private/`.

## Related

- **Roadmap:** this file
- **Completed work:** [ROADMAP-DONE.md](docs/archive/ROADMAP-DONE.md)
- **Retired work:** [ROADMAP-RETIRED.md](docs/archive/ROADMAP-RETIRED.md)
- **UI surface:** [docs/technical/reference/UI-MAP.md](docs/technical/reference/UI-MAP.md)
- **Evidence:** [docs/technical/reference/REFERENCES.md](docs/technical/reference/REFERENCES.md)
- **Decisions:** [docs/technical/decisions/DECISIONS-CURRENT.md](docs/technical/decisions/DECISIONS-CURRENT.md) (full log: [DECISIONS.md](docs/technical/decisions/DECISIONS.md))
- **Open questions:** [docs/technical/reference/OPEN-QUESTIONS-CURRENT.md](docs/technical/reference/OPEN-QUESTIONS-CURRENT.md) (full register: [OPEN-QUESTIONS.md](docs/technical/reference/OPEN-QUESTIONS.md))

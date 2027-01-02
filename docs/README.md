# Documentation index

This is the human entry point to the public documentation. The **authoritative machine-readable
list** is `manifest.yaml`: it defines every document's path, id, title, category, status and
audience, and the Docs viewer is generated from it. This page is a curated entry point; the
manifest is authoritative for metadata and navigation.

Documents are grouped into six shelves. A shelf is the question the reader arrives with; a
document's status is separate and is never a shelf.

| Shelf | Manifest categories | Where to look |
|---|---|---|
| Start here | `overview` | `README.md`, `ROADMAP.md`, `USER-GUIDE.md`, this index |
| User guides | `guides` | [`guides/`](guides/), plus `USER-GUIDE.md` at the root |
| Technical | `technical-architecture`, `technical-methodology`, `technical-readiness`, `technical-features`, `technical-reference`, `technical-decisions` | [`technical/`](technical/) |
| Operations | `operations` | [`operations/`](operations/) |
| Plans and follow-ups | `plans` | [`plans/`](plans/), plus `ROADMAP.md` |
| Historical work | `history` | [`archive/`](archive/) |
| Agent instructions | `agent` | [`agent/`](agent/), plus `AGENTS.md` |
| Internal design | `design` | [`design/`](design/), maintainer-only, not shown in the viewer |

## Status legend

| status | meaning |
|---|---|
| `canonical` | Current guidance for its subject; update it when the behaviour changes |
| `evidence` | Evidence review or analysis that supports a decision; not a how-to |
| `reference` | Registers, schemas, bibliography, format specifications |
| `plan` | Active or gated plan; not yet implemented or not yet closed |
| `archived` | Completed/closed history in [`archive/`](archive/README.md); not current guidance |
| `design` | Internal design specification; not shown in the Docs viewer |

## Start here

Start with [`USER-GUIDE.md`](../USER-GUIDE.md) to use the app, and [`ROADMAP.md`](../ROADMAP.md)
for open work and next actions; the archived roadmap history is in
[docs/archive/ROADMAP-DONE.md](archive/ROADMAP-DONE.md) and
[docs/archive/ROADMAP-RETIRED.md](archive/ROADMAP-RETIRED.md). [`AGENTS.md`](../AGENTS.md) holds
the engineering rules.

## User guides

- [USER-GUIDE.md](../USER-GUIDE.md) — install, run and read the app output.
- [FAQ.md](guides/FAQ.md) — maintained answers to the owner's behaviour questions.
- [AMENDING-THE-PROGRAMME.md](guides/AMENDING-THE-PROGRAMME.md) — changing session templates, accessories,
  volume targets and resolver policy safely.
- [VOLUME-BUDGET.md](guides/VOLUME-BUDGET.md) — the volume landmark operator guide.
- [SESSION-TEMPLATES.md](guides/SESSION-TEMPLATES.md) — template/slot field guide.
- [INJURY-CONFIG.md](guides/INJURY-CONFIG.md) — how to change which lifts load a region, and what moves when you do.

## Technical — architecture and data

- [PYTHON-API.md](technical/reference/PYTHON-API.md) — generate the Python API reference from source docstrings
- [ARCHITECTURE.md](technical/architecture/ARCHITECTURE.md) — layers, data flow, where the LLM sits
- [INTELLIGENCE-IMPLEMENTATION.md](technical/architecture/INTELLIGENCE-IMPLEMENTATION.md) — Training Intelligence implementation: capability layer, envelope, authentication, configuration, read-only execution, MCP transport, audit and limits
- [DATA-MODEL.md](technical/architecture/DATA-MODEL.md) — canonical tables, append-only records
- [DATA-QUALITY.md](technical/architecture/DATA-QUALITY.md) — DQ decision ledger and sentinel questions
- [PERFORMANCE-PROFILE.md](technical/architecture/PERFORMANCE-PROFILE.md) — prescription performance profile
- [PRIVACY.md](technical/reference/PRIVACY.md) — public/private boundary and external-LLM payload rules

## Technical — methodology and prescription

- [METHODOLOGY.md](technical/methodology/METHODOLOGY.md) — versioned decision flow, limitations, never-do list
- [RULES-FORMAT.md](technical/reference/RULES-FORMAT.md) — the constitution format and rule IDs
- [RESOLVER-ALGORITHM.md](technical/methodology/RESOLVER-ALGORITHM.md) — canonical production reference: pools, dwell ordering, beam, evaluator hierarchy, formulas, code map and worked examples
- [RESOLVER-MAIN-LIFTS-VS-ACCESSORIES.md](technical/methodology/RESOLVER-MAIN-LIFTS-VS-ACCESSORIES.md) — production joint resolver, slot roles and the main/support/accessory distinction
- [DWELL-AND-ROTATION.md](technical/methodology/DWELL-AND-ROTATION.md) — how the resolver prefers lifts by completed exposure and explores alternatives
- [WORKOUT-GENERATION.md](technical/methodology/WORKOUT-GENERATION.md) — how a prescription is built
- [VOLUME-MANAGEMENT.md](technical/methodology/VOLUME-MANAGEMENT.md) — landmarks and implementation
- [FREQUENCY-AND-VOLUME.md](technical/methodology/FREQUENCY-AND-VOLUME.md) — sessions-per-week behaviour
- [MINIMUM-SESSION.md](technical/methodology/MINIMUM-SESSION.md) — MOD-MIN-001
- [TECHNIQUE-THROTTLE.md](technical/methodology/TECHNIQUE-THROTTLE.md) — MOD-TECH-001
- [SESSION-TIME.md](technical/methodology/SESSION-TIME.md) — required maximum and MOD-TIME-001
- [CORE-TRAINING.md](technical/methodology/CORE-TRAINING.md) — is the programme doing enough?
- [SPINAL-COST.md](technical/methodology/SPINAL-COST.md), [SPINAL-LOAD-EVIDENCE.md](technical/methodology/SPINAL-LOAD-EVIDENCE.md) — the spinal cost ordinal and its evidence
- [RIR-EVIDENCE.md](technical/methodology/RIR-EVIDENCE.md) — why the effort window is 1–4 with a 2–3 target
- [TRAINING-DYNAMICS.md](technical/methodology/TRAINING-DYNAMICS.md) — testing, rep ranges and undulation
- [TRAINING-GUIDELINES.md](technical/methodology/TRAINING-GUIDELINES.md) — external evidence check on the programme
- [TOP-SET-BACKOFF-EVIDENCE.md](technical/features/TOP-SET-BACKOFF-EVIDENCE.md) — top set plus back-off sets

## Technical — readiness, injury and selection

> **Readiness was retired on 2026-12-06** (`DEC-READINESS-25`). The archived retirement notice is
> [`READINESS.md`](archive/readiness/READINESS.md); what remains is the per-lift adjustment and
> symptom logging below. The superseded design and evidence are kept as historical records.

- [READINESS-SCORE.md](archive/readiness/READINESS-SCORE.md) — the retired composite score (historical)
- [READINESS-WEIGHT-EVIDENCE.md](archive/readiness/READINESS-WEIGHT-EVIDENCE.md) — why the weights were what they were (historical)
- [READINESS-EXERCISE-SELECTION-PLAN.md](archive/readiness/READINESS-EXERCISE-SELECTION-PLAN.md) — retired selection plan (historical)
- [WORKOUT-TYPE-READINESS-EVIDENCE.md](archive/readiness/WORKOUT-TYPE-READINESS-EVIDENCE.md) — readiness, injury and workout type (historical)
- [LIFT-ADJUSTMENT.md](technical/readiness/LIFT-ADJUSTMENT.md) — per-lift components and downward-only rule
- [CONTINUITY.md](technical/readiness/CONTINUITY.md), [INJURY-SIGNAL.md](technical/readiness/INJURY-SIGNAL.md), [SYMPTOM-LOGGING.md](technical/readiness/SYMPTOM-LOGGING.md)
- [FORM-ASSESSMENT.md](technical/readiness/FORM-ASSESSMENT.md), [FORM-PROSPECTIVE.md](technical/readiness/FORM-PROSPECTIVE.md), [FORM-USE-EVIDENCE.md](technical/readiness/FORM-USE-EVIDENCE.md)
- [SELECTION-COMPARABILITY.md](technical/features/SELECTION-COMPARABILITY.md)
- [FATIGUE-SIGNALS.md](technical/features/FATIGUE-SIGNALS.md), [FATIGUE-FITNESS.md](technical/features/FATIGUE-FITNESS.md)

## Technical — features, UI and evidence

- [WEB-UI.md](technical/features/WEB-UI.md) — local web surface and limits
- [UI-MAP.md](technical/reference/UI-MAP.md) — panel/route map and docs links
- [UI-CLI-PARITY.md](technical/reference/UI-CLI-PARITY.md) — parity and intentional gaps
- [OUTCOMES.md](technical/features/OUTCOMES.md) — descriptive 4/8/12-week review
- [MONITORING-ANALYSIS.md](technical/features/MONITORING-ANALYSIS.md) — canonical monitoring analysis, metric catalogue, design history and Phase 5A review
- [TRAINING-DAY-MODEL.md](technical/features/TRAINING-DAY-MODEL.md) — training day and session fragments
- [RETROSPECTIVE-VALIDATION.md](technical/features/RETROSPECTIVE-VALIDATION.md) — retrospective walk-forward method and result
- [LONGEVITY-REVIEW.md](technical/features/LONGEVITY-REVIEW.md) — do the training modalities match the goal?
- [VBT-EVIDENCE.md](technical/features/VBT-EVIDENCE.md), [VBT-CALIBRATION.md](technical/features/VBT-CALIBRATION.md), [VBT-LOAD-VELOCITY.md](technical/features/VBT-LOAD-VELOCITY.md), [VBT-REP-LEVEL.md](technical/features/VBT-REP-LEVEL.md), [REP-VELOCITY.md](technical/features/REP-VELOCITY.md)
- [HR-RECOVERY-PROBE.md](technical/features/HR-RECOVERY-PROBE.md) — per-set heart-rate recovery display and retired probe
- [EXERCISE-DEMANDS.md](technical/features/EXERCISE-DEMANDS.md), [EXERCISE-VARIANTS.md](technical/features/EXERCISE-VARIANTS.md), [JUMP-VARIANTS.md](technical/features/JUMP-VARIANTS.md), [THROW-VARIANTS.md](technical/features/THROW-VARIANTS.md)
- [REGIME-CHANGE.md](technical/features/REGIME-CHANGE.md) — retired main-lift/substitute check, [SELECTION-COMPARABILITY.md](technical/features/SELECTION-COMPARABILITY.md)

## Technical — reference, decisions and registers

- [API.md](technical/reference/API.md) — HTTP API routes, security, limits and errors
- [DECISIONS-CURRENT.md](technical/decisions/DECISIONS-CURRENT.md) — generated current decision registry (active and partially superseded decisions)
- [DECISIONS.md](technical/decisions/DECISIONS.md) — append-only decision log (`DEC-*`) with the full history
- [LIMITATIONS-CURRENT.md](technical/reference/LIMITATIONS-CURRENT.md) — generated current limitations (open, accepted, documented, mitigated)
- [LIMITATIONS-REGISTER.md](technical/reference/LIMITATIONS-REGISTER.md) — full limitations register, including closed/retired history
- [OPEN-QUESTIONS-CURRENT.md](technical/reference/OPEN-QUESTIONS-CURRENT.md) — generated current open/deferred questions
- [OPEN-QUESTIONS.md](technical/reference/OPEN-QUESTIONS.md) — full open-questions register, including closed history
- [REFERENCES.md](technical/reference/REFERENCES.md) — bibliography with DOIs and usage
- [RUST-INPUT-OWNERSHIP.md](technical/reference/RUST-INPUT-OWNERSHIP.md) — field-by-field ownership of the Rust resolver input document and the planned issue [#98](https://github.com/georgesdib/strength-training-app/issues/98) derivation moves
- [SANITY-CHECKS.md](technical/reference/SANITY-CHECKS.md) — external verification of classification and formulas
- [V0-SCOPE.md](technical/reference/V0-SCOPE.md) — the smallest end-to-end slice

## Operations

- [BACKGROUND-JOBS.md](operations/BACKGROUND-JOBS.md) — app-owned scheduler replacing the analytics, cardio-link and plan pre-generation systemd timers
- [PRODUCTION-DEPLOYMENT.md](operations/PRODUCTION-DEPLOYMENT.md) — production deployment and derived-analytics/MCP cutover
- [SERVER-MIGRATION.md](operations/SERVER-MIGRATION.md) — moving the authoritative server to another machine: database and overlay transfer, host configuration, services, cutover and rollback
- [INTELLIGENCE-DEPLOYMENT.md](operations/INTELLIGENCE-DEPLOYMENT.md) — MCP deployment guide: service user, configuration, tokens, systemd unit, logs, revocation, tailnet exposure and limitations (not yet validated on the target host)
- [RELEASING.md](operations/RELEASING.md) — CI, pinned dependencies, release tagging
- [VBT-PLAN-REPAIR.md](operations/VBT-PLAN-REPAIR.md) — audited one-off backfill of missing per-rep targets in a frozen plan

## Plans and follow-ups

- [ROADMAP.md](../ROADMAP.md) — live phase status, next actions and resume checklist.
- [AFC.md](plans/AFC.md) — compatibility pointer; canonical plan in the [portfolio docs/plans](https://github.com/georgesdib/strength-app/blob/main/docs/plans/AFC.md) (AFC-2, AFC-2i, AFC-3 first cut and AFC-4 implemented 2026-11-13)
- [HIGH-INTENSITY-EXPOSURE-PLAN.md](plans/HIGH-INTENSITY-EXPOSURE-PLAN.md) (Phase 3 pending)
- [INJURY-ATTRIBUTION-PLAN.md](plans/INJURY-ATTRIBUTION-PLAN.md) (Phases 1-2 closed; Phase 3 removed)
- [INJURY-AWARE-SELECTION.md](plans/INJURY-AWARE-SELECTION.md) — **implemented 2026-12-12**: automatic soft ranking by active-region load and the required-top-set safety override
- [LLM-INTEGRATION-PLAN.md](plans/LLM-INTEGRATION-PLAN.md) — **superseded as a forward plan** 2026-11-14 by the portfolio [Training Intelligence plan](https://github.com/georgesdib/strength-app/blob/main/docs/plans/TRAINING-INTELLIGENCE.md); retained for the outbound-data inventory, the evaluation gates, the selector retirement and the withdrawn proposer (closed 2026-11-17)
- [PRESCRIPTION-CORE-BOUNDARY.md](plans/PRESCRIPTION-CORE-BOUNDARY.md) — **WP1–WP4 implemented 2026-12-13, WP5 superseded; selection exception closed 2026-12-18 (§12)**: the prescription engine is now a function of an explicit input document, `apply_selection` included; server-only, no Rust, no behaviour change (27 golden and 9 resolver hashes unchanged)
- [PRESCRIPTION-CONFIG-INJECTION.md](plans/PRESCRIPTION-CONFIG-INJECTION.md) — **closed 2026-12-16** — **WP0–WP7 merged 2026-12-15, plus the `utils.paths` conversion and a package-wide config-path guard**: both fixed-template and resolver document builds replay without `config/` (cold-verified, and byte-identical on a read-only production document), schema v7 marks a whole input; **Slice B (uniform entry points) implemented 2026-12-15 and merged 2026-12-16 (WP1b, WP3, WP4)** — every document has a non-disk entry point, the build-path call sites use the supplied document, and a full-document ratchet stubs every configuration loader (it found and closed a structured-top-set policy read); `load()` remains for adapter/tooling only; server-only, no Rust
- [RUST-RESOLVER-PORT.md](plans/RUST-RESOLVER-PORT.md) — **deferred 2026-12-18: the server-sidecar port is a performance option only; no work package is active.** The phone-hosted direction, decision gate and phone-owned training record data track are deferred too; M0a's Python-only boundary subset (validity guard, determinism, error codes, structured decisions) landed 2026-12-18; no Rust work started; revival requires a measured performance need and the Python-authoritative rule amendment
- [RUST-CONFIG-OWNERSHIP.md](plans/RUST-CONFIG-OWNERSHIP.md) — **approved 2027-01-02, not started**: the Rust core resolves configuration, slots and exercise facts itself, one PR per session (issue [#172](https://github.com/georgesdib/strength-training-app/issues/172))
- [WEAKNESS-TARGETING-PLAN.md](plans/WEAKNESS-TARGETING-PLAN.md) (gated)

## Historical work

- [archive/](archive/README.md) — closed audits, completed plans and superseded proposals. Do not
  treat archived text as current guidance; each entry names its current canonical source. The
  W0–W12 working reports are grouped in the [audit appendix](archive/audits/README.md).
- [ROADMAP-DONE.md](archive/ROADMAP-DONE.md) — completed roadmap history.
- [ROADMAP-RETIRED.md](archive/ROADMAP-RETIRED.md) — retired or decided-against work.
- [CHANGELOG.md](../CHANGELOG.md) — dated release and change records.
- Retired readiness documents: [READINESS.md](archive/readiness/READINESS.md) — retirement notice;
  [READINESS-SCORE.md](archive/readiness/READINESS-SCORE.md),
  [READINESS-WEIGHT-EVIDENCE.md](archive/readiness/READINESS-WEIGHT-EVIDENCE.md),
  [READINESS-EXERCISE-SELECTION-PLAN.md](archive/readiness/READINESS-EXERCISE-SELECTION-PLAN.md),
  [WORKOUT-TYPE-READINESS-EVIDENCE.md](archive/readiness/WORKOUT-TYPE-READINESS-EVIDENCE.md).
- [RUBRIC-CALIBRATION.md](archive/RUBRIC-CALIBRATION.md) — dormant calibration loop, B1 outcome and historical-data policy.

## Agent instructions

- [AGENTS.md](../AGENTS.md) — lean engineering entry point.
- [AGENT-WORKFLOWS.md](agent/AGENT-WORKFLOWS.md) — orientation, code layout, tests, documentation, CLI/UI parity.
- [AGENT-MIGRATIONS.md](agent/AGENT-MIGRATIONS.md) — append-only and schema/migration rules.
- [AGENT-DEBUGGING.md](agent/AGENT-DEBUGGING.md) — logs, failure triage, data quarantine and long-running tests.

## Internal design

- [design/](design/) — historical monitoring design records. These are maintained in the repository
  but deliberately not shown in the Docs viewer; they are **public source**, not private data. The
  current summary and metric catalogue are in MONITORING-ANALYSIS.md.

## Client documentation

The native iPhone client is a separate repository, [StrengthApp](https://github.com/georgesdib/StrengthApp).
Its plan, user guide, device acceptance and client documentation index live there:

- [iOS documentation index](https://github.com/georgesdib/StrengthApp/blob/development/docs/README.md)
- [iOS client plan](https://github.com/georgesdib/strength-app/blob/main/docs/plans/IOS-CLIENT-PLAN.md)

The server remains authoritative for the iOS API. The server-side contracts are in
[`design/`](design/) and stay here; do not mirror them in the client repository.

## Shared iOS contracts

Canonical shared iOS server/client phase contracts are maintained in the portfolio repository: https://github.com/georgesdib/strength-app/blob/main/docs/contracts/README.md . The `docs/design/IOS-*-CONTRACT.md` paths retained here are compatibility pointers required by the backend documentation manifest/viewer; they are not authoritative copies.

## Public/private boundary

`private/` is git-ignored and never served by the documentation UI or API; the public manifest
must not reference it. The boundary and its enforcement are documented in
[PRIVACY.md](technical/reference/PRIVACY.md); the manifest test enforces that no public entry resolves under
`private/`.

## Keeping this current

- A new public document lives in the directory for its shelf — `docs/guides/`, `docs/technical/<area>/`,
  `docs/operations/`, `docs/plans/`, `docs/agent/` — and must be added to `manifest.yaml` with the
  matching category, a status and an audience.
- A completed plan or closed audit moves to `docs/archive/` with a row in
  [`archive/README.md`](archive/README.md); its inbound links are updated.
- Do not duplicate a canonical explanation: link to the canonical document instead.
- The manifest and these indexes are checked by `tests/test_docs_manifest.py` and
  `tests/test_docs_consistency.py`. The manifest test also fails when a classified document is not
  in the directory for its category, so the repository tree and the Docs viewer agree.

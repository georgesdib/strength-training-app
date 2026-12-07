# Documentation index

This is the human entry point to the public documentation. The **authoritative machine-readable
list** is `manifest.yaml`: it defines every document's path, id, title, category, status and
audience, and the Docs viewer is generated from it. This page is a curated entry point; the
manifest is authoritative for metadata and navigation.

Start with [`USER-GUIDE.md`](../USER-GUIDE.md) to use the app, and [`ROADMAP.md`](../ROADMAP.md)
for open work and next actions; completed history is in ROADMAP-DONE.md and retired work in ROADMAP-RETIRED.md. [`AGENTS.md`](../AGENTS.md) holds the engineering rules.

## Status legend

| status | meaning |
|---|---|
| `canonical` | Current guidance for its subject; update it when the behaviour changes |
| `evidence` | Evidence review or analysis that supports a decision; not a how-to |
| `reference` | Registers, schemas, bibliography, format specifications |
| `plan` | Active or gated plan; not yet implemented or not yet closed |
| `archived` | Completed/closed history in [`archive/`](archive/README.md); not current guidance |
| `design` | Internal design specification; not shown in the Docs viewer |

## Architecture and data

- [PYTHON-API.md](PYTHON-API.md) — generate the Python API reference from source docstrings
- [ARCHITECTURE.md](ARCHITECTURE.md) — layers, data flow, where the LLM sits
- [INTELLIGENCE-IMPLEMENTATION.md](INTELLIGENCE-IMPLEMENTATION.md) — Training Intelligence implementation: capability layer, envelope, authentication, configuration, read-only execution, MCP transport, audit and limits
- [INTELLIGENCE-DEPLOYMENT.md](INTELLIGENCE-DEPLOYMENT.md) — MCP deployment guide: service user, configuration, tokens, systemd unit, logs, revocation, tailnet exposure and limitations (not yet validated on the target host)
- [DATA-MODEL.md](DATA-MODEL.md) — canonical tables, append-only records
- [DATA-QUALITY.md](DATA-QUALITY.md) — DQ decision ledger and sentinel questions
- [PRIVACY.md](PRIVACY.md) — public/private boundary and external-LLM payload rules
- [RELEASING.md](RELEASING.md) — CI, pinned dependencies, release tagging

## Methodology and prescription

- [AMENDING-THE-PROGRAMME.md](AMENDING-THE-PROGRAMME.md) — user guide to changing session templates, accessories, volume targets and resolver policy safely
- [METHODOLOGY.md](METHODOLOGY.md) — versioned decision flow, limitations, never-do list
- [RULES-FORMAT.md](RULES-FORMAT.md) — the constitution format and rule IDs
- [SESSION-TEMPLATES.md](SESSION-TEMPLATES.md) — template/slot field guide
- [RESOLVER-ALGORITHM.md](RESOLVER-ALGORITHM.md) — canonical production reference: pools, dwell ordering, beam, evaluator hierarchy, formulas, code map and worked examples
- [RESOLVER-MAIN-LIFTS-VS-ACCESSORIES.md](RESOLVER-MAIN-LIFTS-VS-ACCESSORIES.md) — production joint resolver, slot roles and the main/support/accessory distinction
- [DWELL-AND-ROTATION.md](DWELL-AND-ROTATION.md) — how the resolver prefers lifts by completed exposure and explores alternatives
- [WORKOUT-GENERATION.md](WORKOUT-GENERATION.md) — how a prescription is built
- [VOLUME-MANAGEMENT.md](VOLUME-MANAGEMENT.md) / [VOLUME-BUDGET.md](VOLUME-BUDGET.md) — landmarks and operator guide
- [FREQUENCY-AND-VOLUME.md](FREQUENCY-AND-VOLUME.md) — sessions-per-week behaviour
- [MINIMUM-SESSION.md](MINIMUM-SESSION.md), [TECHNIQUE-THROTTLE.md](TECHNIQUE-THROTTLE.md)
- [SPINAL-COST.md](SPINAL-COST.md), [RIR-EVIDENCE.md](RIR-EVIDENCE.md), [TRAINING-DYNAMICS.md](TRAINING-DYNAMICS.md)

## Readiness, injury and readiness-dependent selection

- [READINESS.md](READINESS.md) — derivation, merge, gate and configuration
- [READINESS-SCORE.md](READINESS-SCORE.md) — global/per-lift score, overrides, limits
- [LIFT-ADJUSTMENT.md](LIFT-ADJUSTMENT.md) — per-lift components and downward-only rule
- [CONTINUITY.md](CONTINUITY.md), [INJURY-SIGNAL.md](INJURY-SIGNAL.md), [SYMPTOM-LOGGING.md](SYMPTOM-LOGGING.md)
- [INJURY-CONFIG.md](INJURY-CONFIG.md) — how to change which lifts load a region, and what moves when you do
- [FORM-ASSESSMENT.md](FORM-ASSESSMENT.md), [FORM-PROSPECTIVE.md](FORM-PROSPECTIVE.md), [FORM-USE-EVIDENCE.md](FORM-USE-EVIDENCE.md)
- [READINESS-EXERCISE-SELECTION-PLAN.md](READINESS-EXERCISE-SELECTION-PLAN.md) (implemented policy), [SELECTION-COMPARABILITY.md](SELECTION-COMPARABILITY.md)
- [FATIGUE-SIGNALS.md](FATIGUE-SIGNALS.md), [FATIGUE-FITNESS.md](FATIGUE-FITNESS.md)

## Features, UI and operations

- [WEB-UI.md](WEB-UI.md) — local web surface and limits
- [API.md](API.md) — HTTP API routes, security, limits and errors
- [UI-MAP.md](UI-MAP.md) — panel/route map and docs links
- [UI-CLI-PARITY.md](UI-CLI-PARITY.md) — parity and intentional gaps
- [OUTCOMES.md](OUTCOMES.md), [MONITORING-ANALYSIS.md](MONITORING-ANALYSIS.md)
- [TRAINING-DAY-MODEL.md](TRAINING-DAY-MODEL.md)
- [VBT-EVIDENCE.md](VBT-EVIDENCE.md), [VBT-CALIBRATION.md](VBT-CALIBRATION.md), [VBT-LOAD-VELOCITY.md](VBT-LOAD-VELOCITY.md), [VBT-REP-LEVEL.md](VBT-REP-LEVEL.md), [REP-VELOCITY.md](REP-VELOCITY.md)
- [VBT-PLAN-REPAIR.md](VBT-PLAN-REPAIR.md) — audited one-off backfill of missing per-rep targets in a frozen plan

## Evidence, decisions, registers

- [DECISIONS.md](DECISIONS.md) — append-only decision log (`DEC-*`)
- [REFERENCES.md](REFERENCES.md) — bibliography with DOIs and usage
- [LIMITATIONS-REGISTER.md](LIMITATIONS-REGISTER.md) — living limitation index
- [OPEN-QUESTIONS.md](OPEN-QUESTIONS.md) — live ambiguities and defaults
- [RUBRIC-CALIBRATION.md](RUBRIC-CALIBRATION.md) — dormant calibration loop, B1 outcome and historical-data policy
- [SANITY-CHECKS.md](SANITY-CHECKS.md), [V0-SCOPE.md](V0-SCOPE.md)

## Active and gated plans

- [AFC.md](AFC.md) — compatibility pointer; canonical plan in the [portfolio docs/plans](https://github.com/georgesdib/strength-app/blob/main/docs/plans/AFC.md) (AFC-2, AFC-2i, AFC-3 first cut and AFC-4 implemented 2026-11-13)
- [HIGH-INTENSITY-EXPOSURE-PLAN.md](HIGH-INTENSITY-EXPOSURE-PLAN.md) (Phase 3 pending)
- [INJURY-ATTRIBUTION-PLAN.md](INJURY-ATTRIBUTION-PLAN.md) (Phases 1-2 closed; Phase 3 removed)
- [LLM-INTEGRATION-PLAN.md](LLM-INTEGRATION-PLAN.md) — **superseded as a forward plan** 2026-11-14 by the portfolio [Training Intelligence plan](https://github.com/georgesdib/strength-app/blob/main/docs/plans/TRAINING-INTELLIGENCE.md); retained for the outbound-data inventory, the evaluation gates, the selector retirement and the withdrawn proposer (closed 2026-11-17)
- [WEAKNESS-TARGETING-PLAN.md](WEAKNESS-TARGETING-PLAN.md) (gated)

## Client documentation

The native iPhone client is a separate repository, [StrengthApp](https://github.com/georgesdib/StrengthApp).
Its plan, user guide, device acceptance and client documentation index live there:

- [iOS documentation index](https://github.com/georgesdib/StrengthApp/blob/development/docs/README.md)
- [iOS client plan](https://github.com/georgesdib/strength-app/blob/main/docs/plans/IOS-CLIENT-PLAN.md)

The server remains authoritative for the iOS API. The server-side contracts are in
[`design/`](design/) and stay here; do not mirror them in the client repository.

## Archive and internal design

- [archive/](archive/README.md) — closed audits, completed plans and superseded proposals. Do not
  treat archived text as current guidance; each entry names its current canonical source. The
  W0–W12 working reports are grouped in the [audit appendix](archive/audits/README.md).
- `design/` — internal design specifications (monitoring). These are maintained in the
  repository but deliberately not shown in the Docs viewer; they are **public source**, not
  private data.

## Public/private boundary

`private/` is git-ignored and never served by the documentation UI or API; the public manifest
must not reference it. The boundary and its enforcement are documented in
[PRIVACY.md](PRIVACY.md); the manifest test enforces that no public entry resolves under
`private/`.

## Keeping this current

- A new public document lives in `docs/` (or `docs/archive/` only when it is completed history)
  and must be added to `manifest.yaml` with a category and status.
- A completed plan or closed audit moves to `docs/archive/` with a row in
  [`archive/README.md`](archive/README.md); its inbound links are updated.
- Do not duplicate a canonical explanation: link to the canonical document instead.
- The manifest and these indexes are checked by `tests/test_docs_manifest.py` and
  `tests/test_docs_consistency.py`.


## Shared iOS contracts

Canonical shared iOS server/client phase contracts are maintained in the portfolio repository: https://github.com/georgesdib/strength-app/blob/main/docs/contracts/README.md . The `docs/design/IOS-*-CONTRACT.md` paths retained here are compatibility pointers required by the backend documentation manifest/viewer; they are not authoritative copies.

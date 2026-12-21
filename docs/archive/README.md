# Archive

Completed plans, closed audits and superseded proposals. These documents are **history**, not
current guidance: they are kept for rationale, decisions and the record of what was tried. Do
not update their content except to fix a broken link; if a fact in an archived document is still
current, it belongs in the canonical document linked from the last column. The W0–W12 working
reports are grouped in the [audit appendix](audits/README.md).

The authoritative list of every documentation file, its category and its status is
`docs/manifest.yaml`. Current documents stay in [`docs/`](../README.md).

Retired subsystems are grouped by name: [`readiness/`](readiness/) holds the readiness retirement
notice, score, weight evidence, exercise-selection plan and workout-type evidence, all retired
on 2026-12-06 by `DEC-READINESS-25`. What replaced readiness is the per-lift adjustment and
symptom logging; the current statements are
[LIFT-ADJUSTMENT](../technical/readiness/LIFT-ADJUSTMENT.md) and
[SYMPTOM-LOGGING](../technical/readiness/SYMPTOM-LOGGING.md).

| document | what it records | status | current canonical source |
|---|---|---|---|
| [AUDIT-CLOSEOUT](AUDIT-CLOSEOUT.md) | W0–W12 engine audit outcome and residual limitations | closed 2026-10-23 | [LIMITATIONS-REGISTER](../technical/reference/LIMITATIONS-REGISTER.md) |
| [AUDIT-FOLLOW-UP-PLAN](AUDIT-FOLLOW-UP-PLAN.md) | Post-audit implementation plan | implemented 2026-10-27 | [AUDIT-FOLLOW-UP-REPORT](AUDIT-FOLLOW-UP-REPORT.md) |
| [AUDIT-FOLLOW-UP-REPORT](AUDIT-FOLLOW-UP-REPORT.md) | Verification of the five audit follow-up fixes | closed 2026-10-27 | [LIMITATIONS-REGISTER](../technical/reference/LIMITATIONS-REGISTER.md) |
| [ENGINE-AUDIT-PLAN](ENGINE-AUDIT-PLAN.md) | Original W0–W12 audit plan | closed 2026-10-23 | [AUDIT-CLOSEOUT](AUDIT-CLOSEOUT.md) |
| [IMPLEMENTATION-PLAN-2026-10](IMPLEMENTATION-PLAN-2026-10.md) | Outcomes/longevity/readiness implementation plan | A0–F implemented | [ROADMAP](../../ROADMAP.md) |
| [MODULE-LAYOUT](MODULE-LAYOUT.md) | Original module layout and test strategy | superseded | [ARCHITECTURE](../technical/architecture/ARCHITECTURE.md), [AGENTS](../../AGENTS.md) |
| [NEXT-PHASE-FATIGUE-PLAN](NEXT-PHASE-FATIGUE-PLAN.md) | Lean non-cardio fatigue plan | closed 2026-10-20 | [FATIGUE-SIGNALS](../technical/features/FATIGUE-SIGNALS.md) |
| [PERFORMANCE-CARRYOVER-PHASE0](PERFORMANCE-CARRYOVER-PHASE0.md) | Pre-registered mechanism analysis for performance-informed volume, with its result | closed 2026-11-24 — verdict `stop` | [VOLUME-MANAGEMENT](../technical/methodology/VOLUME-MANAGEMENT.md) |
| [PERFORMANCE-PERSISTENCE-PLAN](PERFORMANCE-PERSISTENCE-PLAN.md) | Continuous next-exposure persistence follow-up, pre-registered and run | closed 2026-11-24 — label `carry-over`; descriptive use only | [SANITY-CHECKS](../technical/reference/SANITY-CHECKS.md) |
| [PROGRAMME-BUILDER-PLAN](PROGRAMME-BUILDER-PLAN.md) | Deterministic template-resolver design and steps 0–6 | closed 2026-11-03 | [ROADMAP](../../ROADMAP.md) §4.25 |
| [READINESS](readiness/READINESS.md) | Readiness retirement notice and what remains | retired 2026-12-06 | [LIFT-ADJUSTMENT](../technical/readiness/LIFT-ADJUSTMENT.md), [SYMPTOM-LOGGING](../technical/readiness/SYMPTOM-LOGGING.md) |
| [READINESS-AUDIT](READINESS-AUDIT.md) | W6 readiness audit | closed | [LIFT-ADJUSTMENT](../technical/readiness/LIFT-ADJUSTMENT.md), [READINESS-SCORE](readiness/READINESS-SCORE.md) |
| [RESOLVER-ACCEPTANCE-AUDIT](RESOLVER-ACCEPTANCE-AUDIT.md) | Resolver acceptance audit | closed 2026-11-03 | [ROADMAP](../../ROADMAP.md) §4.25 |
| [ROADMAP-DONE](ROADMAP-DONE.md) | Completed roadmap history | archived | [ROADMAP](../../ROADMAP.md) |
| [ROADMAP-RETIRED](ROADMAP-RETIRED.md) | Retired or decided-against roadmap work | archived | [ROADMAP](../../ROADMAP.md) |
| [RUBRIC-CALIBRATION](RUBRIC-CALIBRATION.md) | Dormant rubric calibration loop and B1 review | retired 2026-11-18 | [DECISIONS](../technical/decisions/DECISIONS.md), [STRENGTH-PROGRAM-REVIEW](../technical/features/STRENGTH-PROGRAM-REVIEW.md) |
| [TEST-FATIGUE-PLAN](TEST-FATIGUE-PLAN.md) | Narrow test-fatigue proposal | superseded | [HIGH-INTENSITY-EXPOSURE-PLAN](../plans/HIGH-INTENSITY-EXPOSURE-PLAN.md) |
| [UI-DESIGN-IMPLEMENTATION-PLAN](UI-DESIGN-IMPLEMENTATION-PLAN.md) | Six-area UI audit and milestones | closed 2026-10-27 | [WEB-UI](../technical/features/WEB-UI.md), [UI-MAP](../technical/reference/UI-MAP.md) |
| [UI-IMPROVEMENT-PLAN](UI-IMPROVEMENT-PLAN.md) | UI-04/UI-08 and functionality audit | closed 2026-10-27 | [WEB-UI](../technical/features/WEB-UI.md), [UI-MAP](../technical/reference/UI-MAP.md) |
| [UI-MOBILE-AUDIT](UI-MOBILE-AUDIT.md) | iPhone usability and form-control audit | closed 2026-10-28 | [WEB-UI](../technical/features/WEB-UI.md) |
| [VARIANT-PATTERN-AUDIT](VARIANT-PATTERN-AUDIT.md) | Variant pattern/muscle audit | closed 2026-10-20 | [EXERCISE-VARIANTS](../technical/features/EXERCISE-VARIANTS.md) |
| [VOLUME-MODULATION-PLAN](VOLUME-MODULATION-PLAN.md) | Weekly volume target/session-cap programme | closed 2026-10-27 | [VOLUME-BUDGET](../guides/VOLUME-BUDGET.md), [VOLUME-MANAGEMENT](../technical/methodology/VOLUME-MANAGEMENT.md) |
| [W0-EXECUTION-MAP](audits/W0-EXECUTION-MAP.md) | Audit execution map | closed | [AUDIT-CLOSEOUT](AUDIT-CLOSEOUT.md) |
| [W1-W7-ATTENDANCE](audits/W1-W7-ATTENDANCE.md) | Schedule and attendance audit | closed | [FREQUENCY-AND-VOLUME](../technical/methodology/FREQUENCY-AND-VOLUME.md) |
| [W2-LOAD-LINEAGE](audits/W2-LOAD-LINEAGE.md) | Load lineage audit | closed | [DATA-MODEL](../technical/architecture/DATA-MODEL.md) |
| [W3-INTERACTION-MATRIX-2026-10-31](audits/W3-INTERACTION-MATRIX-2026-10-31.md) | 768-case modifier interaction matrix | closed / triaged | [W3-MODIFIER-MATRIX](audits/W3-MODIFIER-MATRIX.md), [LIMITATIONS-REGISTER](../technical/reference/LIMITATIONS-REGISTER.md) |
| [W3-MODIFIER-MATRIX](audits/W3-MODIFIER-MATRIX.md) | W3 modifier-order audit | closed | [WORKOUT-GENERATION](../technical/methodology/WORKOUT-GENERATION.md) |
| [W4-PROGRAMME-EVIDENCE](audits/W4-PROGRAMME-EVIDENCE.md) | Evidence classification for the programme | closed | [METHODOLOGY](../technical/methodology/METHODOLOGY.md) |
| [W5-PROSPECTIVE-EVALUATION](audits/W5-PROSPECTIVE-EVALUATION.md) | Prospective evaluation protocol | closed 2026-12-19 (owner decision, not run) | [OUTCOMES](../technical/features/OUTCOMES.md) |
| [W8-VOLUME-BALANCE](audits/W8-VOLUME-BALANCE.md) | Weekly set/spinal/time balance audit | closed | [VOLUME-MANAGEMENT](../technical/methodology/VOLUME-MANAGEMENT.md) |
| [W9-SPINAL-CAP](audits/W9-SPINAL-CAP.md) | Spinal-cap audit | closed; cap 6 supersedes | [SPINAL-COST](../technical/methodology/SPINAL-COST.md) |
| [W10-AGE](audits/W10-AGE.md) | Age-in-state audit | closed | [DATA-MODEL](../technical/architecture/DATA-MODEL.md) §11 |
| [W11-W12-CLOSEOUT](audits/W11-W12-CLOSEOUT.md) | Documentation consistency and public-data closeout | closed | [PRIVACY](../technical/reference/PRIVACY.md) |

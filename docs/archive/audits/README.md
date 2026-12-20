# Engine audit appendix (W0–W12)

These are the working reports from the October 2026 strength-first engine audit, kept together
as one appendix so the individual provenance of each workstream survives. The closeout is
[`../AUDIT-CLOSEOUT.md`](../AUDIT-CLOSEOUT.md); open residuals are indexed in
[`../../LIMITATIONS-REGISTER.md`](../../technical/reference/LIMITATIONS-REGISTER.md).

Do not update the reports as current guidance. If a finding is still live, it belongs in the
canonical document or the limitations register, not here.

| report | workstream | outcome | current canonical source |
|---|---|---|---|
| [W0-EXECUTION-MAP](W0-EXECUTION-MAP.md) | W0 execution map | scope, modifier ownership/order, input risks, test coverage and candidate findings | [ARCHITECTURE](../../technical/architecture/ARCHITECTURE.md) |
| [W1-W7-ATTENDANCE](W1-W7-ATTENDANCE.md) | W1 schedule / W7 attendance | forecast-deload path and session cap implemented | [FREQUENCY-AND-VOLUME](../../technical/methodology/FREQUENCY-AND-VOLUME.md) |
| [W2-LOAD-LINEAGE](W2-LOAD-LINEAGE.md) | W2 load lineage | bodyweight-basis and incomplete-workout defects fixed | [DATA-MODEL](../../technical/architecture/DATA-MODEL.md) |
| [W3-MODIFIER-MATRIX](W3-MODIFIER-MATRIX.md) | W3 modifier order | six confirmed deload/order/floor/RIR defects, fixed and tested | [WORKOUT-GENERATION](../../technical/methodology/WORKOUT-GENERATION.md) |
| [W3-INTERACTION-MATRIX-2026-10-31](W3-INTERACTION-MATRIX-2026-10-31.md) | W3 interaction matrix | 768-case matrix, triage; LIM-30 closed 2026-10-31 (DEC-W3-03) | [LIMITATIONS-REGISTER](../../technical/reference/LIMITATIONS-REGISTER.md) |
| [W4-PROGRAMME-EVIDENCE](W4-PROGRAMME-EVIDENCE.md) | W4 evidence classification | evidence labels and programme claims | [METHODOLOGY](../../technical/methodology/METHODOLOGY.md) |
| [W5-PROSPECTIVE-EVALUATION](W5-PROSPECTIVE-EVALUATION.md) | W5 prospective evaluation | protocol and implemented read-only summary; closed 2026-12-19 (owner decision, not run) | [OUTCOMES](../../technical/features/OUTCOMES.md) |
| [W8-VOLUME-BALANCE](W8-VOLUME-BALANCE.md) | W8 set/spinal/time balance | four options; no change | [VOLUME-MANAGEMENT](../../technical/methodology/VOLUME-MANAGEMENT.md) |
| [W9-SPINAL-CAP](W9-SPINAL-CAP.md) | W9 spinal cap | explicit high-fatigue costs; cap 6 supersedes the closing cap 3 | [SPINAL-COST](../../technical/methodology/SPINAL-COST.md) |
| [W10-AGE](W10-AGE.md) | W10 age in state | optional birth-year, wording, no age-based load rule | [DATA-MODEL](../../technical/architecture/DATA-MODEL.md) §11 |
| [W11-W12-CLOSEOUT](W11-W12-CLOSEOUT.md) | W11 docs consistency / W12 public data | documentation audit and public-data inventory decision | [PRIVACY](../../technical/reference/PRIVACY.md) |

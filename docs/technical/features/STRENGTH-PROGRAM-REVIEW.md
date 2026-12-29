# Strength programme review — 2026-10-20 (historical review)
> **Superseded in part, 2026-12-25.** The strength-test interface, measured-test calibration and
> cadence reminder were removed. The review below is historical; its test and calibration
> recommendations are not live policy.


> **Readiness retirement, 2026-12-06.** The daily readiness score and `MOD-FAT-001` were removed
> (`DEC-READINESS-25`); no readiness form, score, gate, set valve, registry or readiness CLI/API
> exists. Statements in this document that treat readiness as a live prescription input are
> historical; the live statement is [`docs/READINESS.md`](../../archive/readiness/READINESS.md).

## Current state (2026-12-28)

This document is the historical 2026-10-20 programme review, not the current specification.
The generated block in §1 and the current code/config are authoritative; the retired items below
are history.

- **Current template cycle:** 76.5 working sets/week including 9 optional accessory sets; the
  volume-budget weekly target total is 67.5. Managed pattern targets are squat 7.5 (4.5
  main/support + 3 split squat), hinge 4.5 (3 trap-bar + 1.5 sumo), and bench 9.
- **Readiness:** the score, overrides, per-lift readiness and the volume valve were retired on
  2026-12-06 (`DEC-READINESS-25`). The per-lift performance adjustment remains.
- **Strength testing:** the strength-test interface, measured-test calibration and 3RM/5RM
  cadence reminder were retired on 2026-12-25.
- **Continuity/fatigue:** continuity load scaling and calibration are applied in both paths:
  Python by `DEC-CONTINUITY-06` and flag-on Rust core since schema v14 (PR #108), including
  calibrated-else-fixed bands, the short-gap band, anchor cap and bodyweight set loss. The
  cross-resolver trigger, load-solve and note-shape differences are documented in
  [`RUST-VS-PYTHON-RESOLVER.md`](../methodology/RUST-VS-PYTHON-RESOLVER.md). The fitness-fatigue
  model is shadow/reporting only and does not change loads.
- **Volume:** MRV cap, under-MEV progression and the shared main-lift top-up permission
  (PR #107) apply to both resolver paths. The weekly volume budget is Python-only and opt-in via
  the athlete profile; flag-on Rust drops it (owner accepted, issue #105).
- **Resolvers:** the dynamic resolver is enabled by default; the Rust resolver is opt-in
  (`rust_resolver.enabled`, default off). The paths differ as documented in
  [`RUST-VS-PYTHON-RESOLVER.md`](../methodology/RUST-VS-PYTHON-RESOLVER.md).
- **Grouping (issue #113 stage 2):** candidate membership is collection-derived (stage 1);
  role-quality grouping and the generated table below use the volume target key configured
  per pattern in `config/patterns.v1.yaml`. Optional accessories are structural `choose_one`
  groups; four accessory collections were widened by adding patterns, main/support collections
  are unchanged and the unilateral-hinge/hip-extension overlap is excluded (`DEC-RESOLVER-50`).

## Historical review (2026-10-20)

**Scope:** the strength programme only. Cardio, video, the LLM narrative and the web UI are out
of scope. This is the evidence snapshot; implementation status is recorded in the note and table below.

**Review status: CLOSED 2026-10-20.** No open programme-design items remain here. Future
validation, parent-ratio and targeting work is tracked in [ROADMAP.md](../../../ROADMAP.md) §4.20.

**Implementation note (historical, updated 2026-12-27):** the P0/P1 fixes for power loading,
hinge balance, rolling session types, upper-body row/press, volume management v1 and **selection
comparability** were implemented; Plan A restored squat volume and raised trap-bar hinge volume
while keeping the spinal cap. Later changes superseded parts of this note: readiness and its set
valve were retired (2026-12-06); the strength-test interface, measured-test calibration and
3RM/5RM cadence were retired (2026-12-25); knee-flexion, broad-jump and medicine-ball additions
are in the generated block above. Individualized MRV is closed as not estimable from the
available data; main-lift volume experimentation was deliberately not done. The retrospective
check did not validate a prospective candidate; continuity calibration remains applied by owner
decision (`DEC-CONTINUITY-06`) in both paths (Rust core since schema v14, PR #108, with the
documented cross-resolver differences), and the fatigue model is shadow-only. Weakness/injury
targeting is deferred (`DEC-SELECT-04/05`). The
groups that remain unprescribed are recorded as accepted gaps in `LIM-54`.

**Method:** read the templates, constitution, prescription engine, evidence notes and references;
generated A/B/C prescriptions from the local database; checked the planned weekly dose and the
main evidence claims against the cited literature. The local 12-week audit is in
`private/docs/STRENGTH-PROGRAM-AUDIT.md` (git-ignored, personal data).

---

## 1. The programme as implemented

### Current weekly shape (generated from config)

The tables below are generated from `config/templates/session-types.v1.yaml`, the taxonomy,
`config/volume.v1.yaml` and `PRG-SPINE-001`; run `python tools/programme_summary.py --write`
after a template change. A stale block fails `tests/test_programme_summary.py`.

**Reconciled 2026-10-27** with `DEC-SPINE-05`: the bench+hinge support is the sumo deadlift,
not the single-leg RDL.

<!-- BEGIN GENERATED PROGRAMME SUMMARY -->
<!-- source:sha256:9796b874c9428c34 -->

| session type | work | sets | spinal cost |
|---|---|---|---:|
| **squat** | Box Jump 3×3–5 @ quality stop; SSB Squat 3×3–5 @ RIR 2–3; Bench Press (narrow grip) 3×3–5 @ RIR 2–3; Back Extension 3×10–12 @ RIR 2–3; Dumbbell Row 3×8–12 @ RIR 2–3; Seated Cable Leg Curl 3×8–12 @ RIR 2–3; Ab Wheel 3×6–10 @ RIR 2–3; Dumbell Curl (alternating) 3×8–12 @ RIR 2–3 | 24 | 1 |
| **hinge** | Broad Jump 3×3–5 @ quality stop; Trap-Bar Deadlift 3×3–5 @ RIR 2–3; Bench Press (narrow grip) 3×3–5 @ RIR 2–3; Pull-up 3×6–10 @ RIR 2–3; Dumbbell Row 3×8–12 @ RIR 2–3; Single Leg DB RDL 3×8–10 @ RIR 2–3; Hip Thrust 3×8–12 @ RIR 2–3; Split Squat 3×8–10 @ RIR 2–3; Seated Cable Leg Curl 3×8–12 @ RIR 2–3; Dumbell Curl (alternating) 3×8–12 @ RIR 2–3 | 30 | 2 |
| **bench_squat** | Medicine-Ball Chest Pass 3×3–5 @ quality stop; Bench Press 3×3–5 @ RIR 2–3; Competition Squat 3×3–5 @ RIR 2–3; Dumbbell Row 3×8–12 @ RIR 2–3; Overhead Press (seated) 3×6–10 @ RIR 2–3; Ab Wheel 3×6–10 @ RIR 2–3; Dumbell Curl (alternating) 3×8–12 @ RIR 2–3 | 21 | 1 |
| **bench_hinge** | Medicine-Ball Chest Pass 3×3–5 @ quality stop; Bench Press 3×3–5 @ RIR 2–3; Sumo Deadlift 3×3–5 @ RIR 2–3; Pull-up 3×6–10 @ RIR 2–3; Dumbbell Row 3×8–12 @ RIR 2–3; Overhead Press (seated) 3×6–10 @ RIR 2–3; Ab Wheel 3×6–10 @ RIR 2–3; Dumbell Curl (alternating) 3×8–12 @ RIR 2–3 | 24 | 2.5 |

Over six sessions (two weeks): squat, hinge, bench+squat, squat, hinge, bench+hinge.
Planned average is **76.5 working sets/week** across three sessions.

| volume key | sets/week |
|---|---:|
| power_jump | 9 |
| squat | 7.5 |
| horizontal_push | 9 |
| erector_extension | 3 |
| horizontal_pull | 9 |
| knee_flexion | 6 |
| core | 6 |
| elbow_flexion | 9 |
| hinge | 4.5 |
| vertical_pull | 4.5 |
| hinge_unilateral | 3 |
| hip_extension | 3 |
| vertical_push | 3 |
| **total** | **76.5** |

Slot structure: each `choose_one` group emits exactly one alternative (the first is shown in the session table and counted under its volume key above).
- `accessory_optional` choose_one in squat, hinge, bench_squat, bench_hinge: accessory_arms | accessory_shoulder | accessory_lower_leg | accessory_pull_isolation | accessory_knee_extension | accessory_push_isolation | accessory_hinge_ballistic
- `core` choose_one in squat, bench_squat, bench_hinge: core_anti_extension | core_isometric | core_flexion | core_stability | core_dynamic | core_carry

Counted spinal cost: **4** for the first week (squat, hinge, bench+squat) and **5.5** for the second (squat, hinge, bench+hinge), against a cap of **6**.
<!-- END GENERATED PROGRAMME SUMMARY -->

**Current vs historical numbers.** The generated cycle above is current: 76.5 working sets/week
including 9 optional accessory sets. The volume-budget weekly target total is 67.5; the managed
pattern targets are squat 7.5 (4.5 main/support + 3 split squat), bench 9 and hinge 4.5
(3 trap-bar + 1.5 sumo). October 2026 prose below quoting ~7 squat, 12 bench, ~5 trap-bar or
~6.5 hinge is historical and superseded by these values.

### Effort and progression

- Main lifts: **RIR 2** target, allowed window **RIR 0–4**; RIR 0 is legal but discouraged, max singles and 1RM testing
  inside a block are forbidden.
- Accessories: double progression, hold load until the top of the range on all sets at RIR ≥ 2,
  then add one increment. The prescription rule (`PRG-DP-001`) considers the last four sessions
  containing the lift; the rubric item `PROGRESSION_ADHERENCE` is a **one-session review** using
  the immediately previous session. That difference is intentional and documented in `rubric.py`.
- Main-lift load: solved from the lift's own e1RM (Epley + RIR) with age decay. The measured-test
  calibration, strength-test interface and 3RM/5RM cadence were retired on 2026-12-25.
- Undulation: 4-week cycle (strength / strength / maximal / strength; accessory / volume /
  accessory / volume), only when a block anchor is declared. A scheduled deload week is configured every 6 weeks; reactive triggers still run automatically, but no longer suppress the scheduled question — accepting the scheduled event applies the full-scope deload (`DEC-PROGRAMME-17`).
- Continuity and the other automatic load modifiers can reduce load and add RIR; the automatic
  load-stack floor caps combined decay/adjustment/continuity/deload reductions at 20%. Readiness
  was retired on 2026-12-06 (`DEC-READINESS-25`) and is not a load or volume input. The
  fitness-fatigue model does **not** change loads.
- Exercise selection can apply at most one substitution per slot when explicitly enabled; the
  load is re-solved from the selected lift's history. A/B/C comparability classes gate
  automatic application, and the LLM may only choose from the Python-filtered list.

---

## 2. Evidence check

Legend: **Strong** = consistent meta-analytic evidence; **Moderate** = a reasonable body of
evidence with caveats; **Weak/Methodology** = plausible practice or product decision, not
settled by trials.

| # | Claim in the programme | Evidence status | What the evidence says | Verdict |
|---|---|---|---|---|
| 1 | 3×/week full-body is a good strength frequency | Moderate | When weekly volume is equated, higher frequency appears to help strength somewhat; 3× full-body is within the supported range. Frequency is not a free extra dose. ([frequency meta-analysis](https://pubmed.ncbi.nlm.nih.gov/30076500/); [2025 dose-response](https://link.springer.com/article/10.1007/s40279-025-02344-w)) | Supported |
| 2 | Weekly volume around the current plan is enough | Moderate | Hypertrophy rises with weekly volume to roughly 10+ sets per muscle with diminishing returns; strength is less volume-dependent. The current plan has 7.5 squat (4.5 main/support + 3 split squat), 9 bench and 4.5 hinge sets/week (3 trap-bar + 1.5 sumo), plus optional accessory volume. ([Schoenfeld 2017](https://www.tandfonline.com/doi/abs/10.1080/02640414.2016.1210197); [2025 dose-response](https://link.springer.com/article/10.1007/s40279-025-02344-w)) | Supported after Plan A; hinge below bench volume |
| 3 | Main lifts at 3–5 reps | Strong for strength | Heavy, lower-rep training is more specific for 1RM strength when effort is matched. ([Hammert 2026](https://doi.org/10.1007/s40279-025-02370-8)) | Supported |
| 4 | RIR 2 target, RIR 0–4 allowed, RIR 0 discouraged and never targeted | Moderate | Strength gains are similar across a wide RIR range; non-failure is at least as good for dynamic strength; hypertrophy improves closer to failure; RIR self-estimation carries meaningful error. ([Robinson 2024](https://doi.org/10.1007/s40279-024-02069-2); [Wu 2026](https://doi.org/10.1186/s13102-026-01861-z); [RIR-EVIDENCE](../methodology/RIR-EVIDENCE.md)) | Supported and conservative |
| 5 | Accessories at RIR 2 with double progression | Moderate | The effort is defensible for a back-sensitive athlete, but hypertrophy-oriented accessory work may progress more slowly than a failure-inclusive programme. This is a deliberate trade-off, not an evidence claim that RIR 2 is optimal. | Coherent trade-off |
| 6 | Power work: box jump on squat, broad jump on hinge, medicine-ball throw on both bench days, 3×3–5, quality stop | Moderate for function, weak for this exact dose | Power training improves physical function in older adults, with low certainty; the exact 3–5 set prescription is practice, not a validated protocol. Horizontal plyometric training has a direction-specific advantage without a significant vertical penalty. Throw-specific bench evidence is sparse. ([power meta-analysis](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC9096601/); [jump evidence](JUMP-VARIANTS.md); [throw evidence](THROW-VARIANTS.md)) | Kept as practice; broad jump and medicine-ball throw added as complements (`DEC-POWER-04/05`) |
| 7 | 4-week undulating cycle | Moderate | Linear and undulating periodization produce comparable strength and body-composition outcomes. DUP is variety/fatigue management, not a superiority claim. ([Zhang 2026](https://doi.org/10.3389/fpubh.2026.1707627)) | Supported as structure, not advantage |
| 8 | Scheduled and reactive deload policy | Weak/Methodology | Practical deload recommendations exist, but the comparative evidence for a fixed deload schedule is thin. The implemented policy is a low-volume week every six weeks plus reactive triggers, explicitly framed as fatigue management rather than a proven strength intervention. ([practical deload review](https://shura.shu.ac.uk/35313/3/Bell-APracticalApproach%28AM%29.pdf)) | Implemented as a policy; evidence remains weak |
| 9 | Readiness reduces load, not volume (historical) | Moderate/Weak | Autoregulated load has not clearly beaten standard percentage prescription; readiness is a fatigue-management tool, not a proven strength optimiser. ([Hickmott 2022](https://doi.org/10.1186/s40798-021-00404-9)) | Retired 2026-12-06 (`DEC-READINESS-25`); not live policy |
| 10 | Trap-bar hinge is the main hinge; direct erector work is not stacked with it | Moderate for trap-bar biomechanics; methodology for the stacking rule | Trap-bar deadlift has lower peak lumbar moments than a straight bar. The no-stacking rule is plausible fatigue management but not established by trials. ([Swinton 2011](https://doi.org/10.1519/JSC.0b013e3181e73f87); [TRAINING-GUIDELINES](../methodology/TRAINING-GUIDELINES.md)) | Trap-bar supported; stacking is methodology |
| 11 | Continuity bands calibrated from returns (Python and Rust) | Weak for fixed cut-points; improving with calibration | Detraining occurs within weeks, but exact −5%/−10% cut-points are assumptions. The calibration model estimates observed e1RM retention per band and falls back to fixed values when a band is sparse; it is applied in Python by `DEC-CONTINUITY-06` and core-owned in flag-on Rust since schema v14 (PR #108), with the documented cross-resolver differences. ([CONTINUITY](../readiness/CONTINUITY.md); [Yamashita 2023](https://doi.org/10.1371/journal.pone.0288344)) | Applied in Python; core-owned in Rust (schema v14) |
| 12 | Exercise selection can substitute variants | Weak for algorithmic selection; strong for specificity | Specificity matters; variation is not automatically beneficial. There is no trial showing algorithmic selection beats a fixed programme. Substituting a different load basis is a programme change, not a neutral swap. ([specificity review](https://pubmed.ncbi.nlm.nih.gov/7674868/); [exercise variation review](https://recyt.fecyt.es/index.php/retos/article/download/106279/80441)) | Useful shadow tool; needs guardrails |
| 13 | Strength is associated with longevity (outcome evidence) | Moderate observational | Higher strength is associated with lower all-cause mortality; this is association, not proof that a particular programme causes longevity. ([Jochem 2019](https://doi.org/10.1016/j.jamda.2019.05.015)) | Supports the goal, not the exact dose; in-app strength-test interface/calibration retired 2026-12-25 |

### Evidence limitations

- Most sources are short-term resistance-training trials in varied populations; this athlete's
  back history and adherence pattern are not represented.
- Several programme rules are explicitly methodology, not evidence: direct-erector scheduling,
  the spinal-exposure cap, the exact accessory RIR floor, and the 3×/week structure.
- The e1RM and load solver introduce measurement error; the programme's apparent precision is
  greater than the underlying RIR/e1RM data.
- No evidence supports the current exercise-selection algorithm as a strength intervention.

---

## 3. Critique

### What is good

1. **The core strength dose is evidence-aligned.** Three full-body sessions, 3–5 reps on the
   main lifts, RIR 2 target with 0–4 legal, and no failure is a coherent strength programme.
2. **It is safety-conscious without being fear-driven.** RIR 0 is not targeted (and is surfaced as suspect) and max singles are excluded;
   direct erector work is separated from the hinge; trap bar is used; continuity and injury
   ceilings can only reduce load. This fits a lifter with a back history.
3. **The deterministic layer is strong.** Loads are solved from lift-specific e1RM, every item
   cites a rule, constraints and injury signals are applied, and the LLM cannot compute or veto.
4. **Progression is explicit.** Double progression for accessories, e1RM-based loading for main
   lifts, and a configurable undulating cycle are all auditable.
5. **The system is honest about uncertainty.** The fatigue model is shadow-only; both continuity
   paths have a calibrated/fixed fallback, with their differences documented; the evidence notes
   distinguish assumptions from findings.
6. **The power and pulling additions are directionally right.** Power work and a vertical pull
   are better than a pure squat/bench/deadlift programme for a longevity-first athlete.

### What is weak or risky

#### A. Main-lift volume — historical resolution; current numbers in §1

**Historical (2026-10-20; Plan A + session types).** The original plan gave bench 12 sets/week,
squat 7 sets/week and hinge 4 sets/week once. The rolling programme initially restored squat but
left heavy hinge at 4 and squat at ~5.5; Plan A corrected that to squat **~7** and trap-bar
**~5** sets/week. The added hinge is a sumo deadlift support, a second heavy hinge exposure;
the weekly hinge figure at that point was ~6.5 sets (5 trap-bar + 1.5 sumo). Those figures are
superseded by the generated block above: current squat target 7.5 (4.5 main/support + 3 split
squat), hinge target 4.5 (3 trap-bar + 1.5 sumo), bench target 9; hinge remains below bench.

That was a **volume-first** resolution: the evidence favours added volume over added frequency
when weekly volume is matched, and a second heavy hinge would exceed the spinal cap. The spinal
cap remains the hard ceiling.

#### B. Power work loading — applied

**Applied 2026-10-20.** The power slot now uses `load_source: bodyweight`; it ignores stored
external load and e1RM history, carries no double-progression citation, and stops on quality
loss. `box_jump` remains bodyweight-only in the taxonomy. Loaded power work, if wanted,
must be a separate variation with its own prescription, not this slot.



#### C. Exercise selection comparability — applied

**Applied 2026-10-20.** The selector now classifies every candidate against the current lift:

- **A** — load-comparable; auto-eligible;
- **B** — near-comparable (same pattern, changed grip/bar/ROM/stability); explicit
  confirmation required;
- **C** — different lift/load basis; hidden by default and never applied automatically.

The load is always re-solved from the selected lift's own history; the old load/citation is not
transferred. The implementation is in `config/selection-comparability.v1.yaml`,
`prescribe/selection.py`, `prescribe/engine.py`, the CLI and the Workflow preview. Evidence and
the class boundary are in [SELECTION-COMPARABILITY.md](SELECTION-COMPARABILITY.md)
(`DEC-SELECT-03`, Q21).

#### D. Scheduled deload — applied

**Applied 2026-10-20 (`DEC-PROGRAMME-05`).** A configurable low-volume week runs every six weeks
from the declared block anchor. It removes one set from each item (minimum two), reduces load
by 10% and adds one RIR under `MOD-DELOAD-001`; reactive triggers (two weeks over the spinal cap
or two flares) still apply. The evidence for a fixed deload is weak, so this is described as
fatigue management, not a proven strength intervention. The readiness set valve was retired on
2026-12-06 (`DEC-READINESS-25`); deload and the other safety rules remain.

#### E. Upper-body balance — applied

**Applied 2026-10-20.** The session types now include a horizontal row on every session and a
vertical press on the bench-heavy sessions; the vertical pull remains. This closes the original
gap without changing the bench main-lift volume.

#### F. Rolling next-session policy — applied

**Applied 2026-10-20.** New prescriptions use session types and a rolling next-session rule;
Canonical session types now replace the old labels. The forecast shows a
calendar, but the day's session is selected from the rolling balance rather than a strict
session-type sequence.

**Applied above:** the rolling rule preserves the main-lift balance without a strict weekly
A/B/C calendar. This is a scheduling policy, not a new training principle.

#### G. Readiness set reduction — retired

**Applied 2026-10-20; removed 2026-12-06 (`DEC-READINESS-25`).** No readiness score, gate, set
reduction or valve exists; readiness is not a prescription input. The retrospective per-lift
performance adjustment remains independent of preparedness. Exercise selection remains
restricted by the A/B/C comparability guard.

#### H. Main-lift progression depends on e1RM estimates

The solver uses e1RM from recent sets with age decay; the measured-test calibration was retired
on 2026-12-25. It inherits RIR estimation error and formula error, and e1RM can drift without a
deliberate test point.

**Historical suggestion (retired):** the 3RM/5RM cadence reminder and `test` interface were
removed on 2026-12-25. No routine 1RM or submaximal-test cadence is scheduled.

### Is it good?

**Yes as a safe, evidence-aware and now reasonably balanced strength programme. No as a
finished, validated or fully fatigue-managed programme.**

The core — 3×/week full body, 3–5 reps, RIR 2, no failure, autoregulated load, conservative
back rules — is defensible and better than most generic templates. The original weaknesses were
programme-design imbalances and one concrete power-load bug, not a bad philosophy.

The current template includes the fixes that mattered:

1. rebalanced hinge and squat volumes — **done** (Plan A + session types);
2. bodyweight-only power slot — **done**;
3. horizontal pulling and a vertical press — **done**;
4. comparability-guarded selection — **done**;
5. fatigue-management valve — **done**: volume cap, reactive and scheduled deload, injury ceiling
   and continuity; the readiness set valve was retired on 2026-12-06.

The remaining gaps are data depth and model validation, not a missing deload policy.

---

## 4. Suggested changes, prioritised

Status reflects the implementation, not only the original recommendation.

### Implementation checklist

- [x] Power work bodyweight/implement-only.
- [x] Rolling session types instead of rigid A/B/C.
- [x] Upper-body row in every session.
- [x] Overhead press on bench-emphasis sessions.
- [x] Readiness set reduction (accessories + main lifts) and editable valve — **retired 2026-12-06** (`DEC-READINESS-25`).
- [x] Continuity calibration from observed returns, with fixed-band fallback — Python path and flag-on Rust core since schema v14 (PR #108).
- [x] Dorsiflexion readiness category for the tib-bar lift — **retired with readiness**; no live category.
- [x] Volume v1: ledger, MEV/MAV/MRV, conservative MRV cap.
- [x] Selection comparability A/B/C guard.
- [x] Plan A: squat ~7 sets/week, trap-bar ~5 sets/week and sumo ~1.5 sets/week — historical; current generated targets are in §1.
- [x] Scheduled deload / broader fatigue-management policy (`DEC-PROGRAMME-05`).
- [x] Under-MEV progression (`MOD-VOL-002`); the shared main-lift top-up permission is in PR #107.
- [x] MRV question closed — not estimable without independent volume variation; no experiment.
- [x] 3RM/5RM calibration cadence (`test --status`) — **retired 2026-12-25**.
- [x] Explicit warm-up prescription (50/70/85 ramp).
- [x] Review closed: prospective validation is moved to ROADMAP-RETIRED.md §4.20 as a gate for a future candidate. The retrospective check rejected the current continuity/fatigue models; no prospective period is active.
- [x] Parent-variant e1RM ratios moved to ROADMAP-RETIRED.md §4.20. Weakness/injury targeting is deferred there (`DEC-SELECT-04/05`); only the display-only own-history context is implemented.

| priority | change | reason | effort | status |
|---|---|---|---|---|
| P0 | Fix power items: bodyweight/implement only, no e1RM/double progression | A loaded box jump is not the intended stimulus | Small | **Done** |
| P0 | Rebalance main-lift volume: restore squat and raise hinge volume without breaking the spinal cap | Historical 4 hinge vs 12 bench and reduced squat was not a balanced strength dose | Medium | **Done (historical)** — Plan A, volume-first; current targets are in §1 |
| P0 | Restrict automatic selection to load-comparable variants; require confirmation for different implements | Prevents a valid load solve from silently changing the stimulus | Medium | **Done** (A/B/C guard) |
| P1 | Add a horizontal row and a vertical press (3 sets each), or explicitly trade bench accessory volume | Upper-body balance and shoulder health | Small | **Done** |
| P1 | Add a scheduled low-volume week or a readiness set-reduction option | Scheduled/reactive deload policy exists; evidence is weak, and the readiness set valve was retired | Medium | **Done** — scheduled deload (`MOD-DELOAD-001`); readiness valve retired 2026-12-06 |
| P1 | Define a rolling next-session policy that preserves A/B/C balance across missed weeks | Current fixed sequence is brittle | Medium | **Done** (session types) |
| P2 | Schedule a 3RM/5RM calibration every 8–12 weeks; no routine 1RM | Keeps e1RM honest without adding maximal testing | Small | **Done (historical)** — 10-week reminder; retired 2026-12-25 |
| P2 | Add warm-up/ramp sets to the prescription or document the assumption explicitly | The template only describes working sets | Small | **Done** — 50/70/85 ramp |
| P2 | Validate the calibrated continuity and selection models prospectively before letting them drive loads automatically | Avoid overfitting to a small, noisy log | Large | **Moved** to ROADMAP-RETIRED.md §4.20 — no candidate; continuity calibration remains applied in both paths (`DEC-CONTINUITY-06`; Rust core since schema v14, PR #108) |
| P3 | Parent-variant e1RM ratios and weakness/injury selection | Useful later, but not needed to fix the current programme | Large | **Moved** to ROADMAP-RETIRED.md §4.20; targeting deferred (`DEC-SELECT-04/05`) |

## 5. Bottom line

- **Evidence-aligned:** frequency, heavy main-lift reps, RIR buffer, no-failure, autoregulated
  load, trap-bar choice, strength outcomes; the in-app test interface is retired.
- **Methodology, not evidence:** erector scheduling, spinal cap, exact accessory RIR, 3×/week
  calendar.
- **Weakest links now:** data depth and future model validation; neither is a programme-design
  defect in the current template.
- **Verdict:** a good, safer and more balanced default for a back-sensitive lifter. The review
  is **closed**; future model/ratio/targeting work is in ROADMAP-RETIRED.md §4.20.

---

## 6. Sources

Primary sources used in this review:

- [Robinson et al. 2024, proximity to failure](https://doi.org/10.1007/s40279-024-02069-2)
- [Wu et al. 2026, non-failure vs failure](https://doi.org/10.1186/s13102-026-01861-z)
- [Refalo et al. 2023, failure and hypertrophy](https://doi.org/10.1007/s40279-022-01784-y)
- [Hammert et al. 2026, load specificity](https://doi.org/10.1007/s40279-025-02370-8)
- [2025 resistance-training dose response](https://link.springer.com/article/10.1007/s40279-025-02344-w)
- [Schoenfeld et al. 2017, weekly volume](https://www.tandfonline.com/doi/abs/10.1080/02640414.2016.1210197)
- [Frequency meta-analysis](https://pubmed.ncbi.nlm.nih.gov/30076500/)
- [Zhang et al. 2026, linear vs undulating](https://doi.org/10.3389/fpubh.2026.1707627)
- [Hickmott et al. 2022, autoregulation](https://doi.org/10.1186/s40798-021-00404-9)
- [Power training in older adults](https://www.ncbi.nlm.nih.gov/pmc/articles/PMC9096601/)
- [Practical deload review](https://shura.shu.ac.uk/35313/3/Bell-APracticalApproach%28AM%29.pdf)
- [Swinton et al. 2011, trap-bar biomechanics](https://doi.org/10.1519/JSC.0b013e3181e73f87)
- [Yamashita et al. 2023, detraining](https://doi.org/10.1371/journal.pone.0288344)
- [Jochem et al. 2019, strength and mortality](https://doi.org/10.1016/j.jamda.2019.05.015)
- [Specificity review](https://pubmed.ncbi.nlm.nih.gov/7674868/)
- [Exercise variation review](https://recyt.fecyt.es/index.php/retos/article/download/106279/80441)

Internal evidence notes: [`TRAINING-GUIDELINES.md`](../methodology/TRAINING-GUIDELINES.md),
[`RIR-EVIDENCE.md`](../methodology/RIR-EVIDENCE.md), [`TRAINING-DYNAMICS.md`](../methodology/TRAINING-DYNAMICS.md),
[`CONTINUITY.md`](../readiness/CONTINUITY.md), [`REFERENCES.md`](../reference/REFERENCES.md).

## Related

- **UI surface:** [UI-MAP.md](../reference/UI-MAP.md)
- **Evidence:** [REFERENCES.md](../reference/REFERENCES.md)
- **Decisions:** [DECISIONS.md](../decisions/DECISIONS.md)
- **Open questions:** [OPEN-QUESTIONS.md](../reference/OPEN-QUESTIONS.md)
- **Roadmap:** [ROADMAP.md](../../../ROADMAP.md)

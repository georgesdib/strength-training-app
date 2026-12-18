# SANITY CHECKS — external verification of classification and formulas

The exercise taxonomy and the arithmetic in `strength_coach/domain/` were written from
training-domain reasoning, then checked against published material. This file records what
was checked, what the check changed, and what remains unverifiable.

Status legend: `CONFIRMED` (source agrees), `CORRECTED` (source contradicted the choice,
config changed), `UNVERIFIABLE` (no source can settle it), `CONTESTED` (credible
disagreement in the literature).

---

## A. Exercise taxonomy

| Claim | Verdict | Basis |
|---|---|---|
| A trap-bar pull is a **hinge** pattern | CONFIRMED | Universally classed as a hip-hinge/deadlift variant; handle position changes torso angle, not the movement pattern. |
| A trap bar has **lower lumbar demand** than a straight bar | CONFIRMED (direction) | The neutral-grip, higher-handle position reduces the trunk flexor moment. Exact ratio is not measurable from a log, hence an ordinal `spinal_cost` with an explicit ASSUMPTION tag. |
| Trap bar still counts as a high-fatigue spinal exposure | CONFIRMED by the programme | It stays in the high-fatigue set even though it is the mildest member. |
| "Hyperextension" and "back extension" name the same movement family | CONFIRMED | The 45-degree back-extension bench is commonly called a hyperextension; Starting Strength's own forum uses the terms interchangeably ([startingstrength.com](https://startingstrength.com/resources/forum/mark-rippetoe-q-and-a/27855-extensions.html)). This validates a *forward-only* synonym — it says nothing about whether historical rows used the same bench, so backward mapping stays disabled. |
| Reverse hyperextension is **not** direct erector work | CONTESTED | Usually described as glute/hamstring dominant with high erector involvement, not isolated spinal-erector loading. Kept `direct_erector: false` **and** added `substitutable_for_back_extension: false`, so it can never satisfy the erector dose even if the label is debated. |
| Good morning is high spinal cost | CONFIRMED | Long lever arm, barbell on the back, high lumbar moment. |
| Jefferson curl is direct erector work | CONFIRMED | Loaded spinal flexion/extension is its purpose. |
| Kettlebell swing is **not** high-fatigue spinal | CONFIRMED (spirit) | Ballistic hip hinge: high velocity, short spinal loading duration. Split into its own `hinge_ballistic` pattern so it never consumes a spinal-cap slot. |
| Ab wheel is core, not erector dose | CONFIRMED | Anti-extension isometric; erectors stabilise but are not the trained target. |
| Planks log **seconds** in a reps column | CONFIRMED by the data | Values in the tens-to-hundreds for a hold are durations, not repetitions. Modelled as `rep_semantics: seconds`. |
| Pause-bench variants are programme lifts | CORRECTED | They had been left as generic accessories; the brief's hinge day allows "close-grip **or pause** bench", so `bench_press_pause` is a first-class main lift with `vbt_family: bench`. |
| A non-main-lift squat may still be a primary compound | CORRECTED | Front squat, high-bar squat and the other variants keep `main_lift: false` while carrying `primary_compound: true` and `programme_slot_of`, so an effort rule scoped only to `main_lift` would still leave most heavy squatting unregulated. The competition squat was promoted to `main_lift: true` later (`DEC-PROGRAMME-10`, 2026-11-24) because the athlete trains it as a main lift; it keeps `primary_compound: true` and `programme_slot_of`. |

### Ordering bugs these checks surfaced
Regex order is the fragile part of a taxonomy, and two real misclassifications were caught by
running the profiler against a real export rather than by reading the config:

* `Lying Leg Curls` matched the biceps `curl` pattern → knee-flexion patterns now run first.
* Pause-bench variants fell through to the generic horizontal-push accessory bucket.

Both have regression tests in `tests/test_exercises.py`.

---

## B. What the logging app itself is doing

The app's product page confirms three things that matter for design
([sheikogold.com](https://sheikogold.com/home/)):

1. **Readiness capture matches the export** — "typical readiness questions... optional inputs
   like HRV, RHR, & BF%". The readiness columns are app-native, not user-invented.
2. **Workouts are generated on demand and valid for a bounded window** — so one workout is
   one session, but the export carries no session id. This independently confirms that
   session reconstruction is required and that a date is the only boundary available.
3. **The app deliberately rotates exercises**: it "will sometimes assign you new exercise
   variations to test out... It'll treat each exercise variation it assigns as a stress test."

Point 3 has a direct design consequence: **high exercise rotation may be prescribed, not
chosen.** In a representative export the carry-over of exercise choice within three sessions
is markedly higher for self-directed sessions than for app-assigned ones.

**Consequence:** the session-provenance label is the only signal available for this
distinction, and the rotation rubric must be split by it. A critique that penalises rotation
without conditioning on provenance penalises the athlete for following the prescription.

---

## C. Formulas and feature logic

| Choice | Verdict | Basis and consequence |
|---|---|---|
| Within-set **velocity loss** can be computed | **CORRECTED — impossible** | Velocity loss is defined from the series of individual rep velocities inside a set; the literature reports per-repetition mean propulsive velocity across a set ([Wiley/Physiological Reports](https://physoc.onlinelibrary.wiley.com/doi/pdfdirect/10.1113/EP093514)). A per-set average has no within-set variance, so the rubric must use a clearly labelled **set-to-set decay proxy** or report the metric as not measurable. |
| Epley e1RM | CONFIRMED with a caveat | Epley and Brzycki are accurate at low rep counts and degrade as reps rise ([sportRxiv](https://sportrxiv.org/index.php/server/preprint/download/971/2090/1978)). e1RM is therefore computed only for `reps <= 10` (configurable) and tagged `e1rm_quality: ok|degraded`; above a hard cap it is refused outright. |
| RIR-adjusted e1RM via `w * (1 + (reps + RIR)/30)` | **ASSUMPTION** | "Add RIR to reps" is a common practical convention (e.g. consumer RIR-aware calculators such as [TrainerStudio](https://www.trainerstudio.com/en/tools/1rm-calculator)) but it is an approximation, not a validated equation. Stored with `rir_adjustment: epley_plus_rir` so a series can be recomputed under another convention. Never presented as measured. |
| e1RM is meaningful for every exercise | **CORRECTED — no** | It is suppressed for bodyweight/erector work and for partial-ROM variants (rack pull, RDL, good morning), where the extrapolation produces an inflated index rather than a maximal estimate. A variant "e1RM" exceeding the competition lift's is the tell. |
| ACWR as a hard rule | **CONTESTED — demoted** | The "sweet spot" reading is actively disputed ([Europe PMC critique](https://europepmc.org/article/pmc/7485291); [Gabbett](https://www.taylorfrancis.com/chapters/edit/10.4324/9781315542348-9/workload-monitoring-athlete-management-tim-gabbett)). Advisory feature only; may never veto. |
| Session duration can be measured | **CORRECTED — impossible** | No timestamps anywhere in the export. The time cap cannot be scored; only a set-count proxy, which must be labelled as such. |
| Symptoms / flare tracking | UNVERIFIABLE | No such field exists in either export. Symptom-dependent rules cannot run without a new manual input. |

---

## D. Assumptions this file creates or confirms

- **ASSUMPTION-05** — the switch date is the athlete's recorded approximation. The
  identity of "Competition Deadlift" is date-scoped (`DEC-TRAPBAR-02`), and the exact date may
  need correcting.
  Inferred from the log name; not verifiable from data.
- **ASSUMPTION-02** — `spinal_cost` values are an ordinal design choice, not a measurement.
  Sumo at 2.5 is a half-step the athlete chose: each of sumo and the trap bar has evidence of
  lower sagittal demand than a conventional pull (Swinton 2011 for the trap bar; Hanen 2025 for
  sumo), but no study ranks them against each other (`docs/technical/methodology/SPINAL-COST.md`).
  Must be calibrated against symptom history.
- **ASSUMPTION-06** — a 4-week symptom-free streak with loaded sessions is treated as weak
  positive evidence for a suitability review. Relapse is common, so this is a prompt to look,
  not a clearance (`DEC-BACKSIGNAL-01`). Since `DEC-INJURY-02`, four weeks is the **base** of a
  scaled window, not the whole rule.
- **ASSUMPTION-08** — the injury window scales by 14 days and 2 tolerated sessions per prior
  flare, capped at 84 days and 12 sessions. The predictor (more than two previous episodes) is
  from da Silva 2019; the step sizes are a design choice (`DEC-INJURY-02`).
- **ASSUMPTION-09** — a loaded session is verified as tolerated by a symptom reading within
  7 days and no flare in that window. The direction (pain-guided progression) is supported in
  tendinopathy; the 7-day window is not measured (`DEC-INJURY-03`).
> **Retired 2026-12-06:** the readiness composite, its weights, cut-points, per-lift score and
> 20% cap were removed with readiness (`DEC-READINESS-25`). ASSUMPTION-11/12/14/15/18/21 below and
> the readiness clause of ASSUMPTION-34 are historical records of that retired design;
> ASSUMPTION-13's injury ceilings and the remaining injury assumptions still apply.

- **ASSUMPTION-11** — *(historical)* the readiness composite used equal weights over present
  subjective fields as a transparent starting point; the weights were not validated.
- **ASSUMPTION-12** — *(historical)* per-lift readiness was constructed from global readiness,
  an optional self-rating and an injury ceiling; no validated per-lift instrument existed. The
  per-lift performance adjustment that replaced it is in `LIMITATIONS-62`.
- **ASSUMPTION-13** — the injury ceiling (active 0.50/0.60) is a design choice, not a
  measurement; monitoring no longer caps since `DEC-INJURY-07`.
- **ASSUMPTION-14** — *(historical)* readiness cut-points, load factors and the
  combined-reduction cap were design choices, not findings.
- **ASSUMPTION-15** — *(historical)* three core subjective fields were the minimum for a
  numeric score; a design choice, not a finding.
- **ASSUMPTION-18** — *(historical)* the old per-lift readiness values were a black-box
  reference, not ground truth; calibration measures mimicry, not validity.
- **ASSUMPTION-19** — *(historical)* readiness overrides were bounded by constraints and injury
  ceilings; "override wins" applied to the computed readiness score only. The override was
  removed with readiness (`DEC-READINESS-25`).
- **ASSUMPTION-20** — calibration features and the date split are design choices until tested.
- **ASSUMPTION-21** — *(historical)* the 20% cap on combined readiness + continuity reduction
  was a guardrail, not an evidence-based threshold; the continuity cap remains.
- **ASSUMPTION-22** — main-lift load features are used only in calibration and only from data
  available before the session.
- **ASSUMPTION-23** — the proposed core dose (2 sessions/week, 2-3 sets, 30-60 s holds,
  anti-extension + anti-rotation/lateral, progressed by load/leverage) is a synthesis of the
  evidence, not a validated minimum. The evidence gives no dose-response for this population
  (`docs/technical/methodology/CORE-TRAINING.md`).
- **ASSUMPTION-34** — *(historical)* the readiness-drop gate for exercise substitution used the
  prior 28 days, a 10-reading minimum, an absolute 0.70 guard, a 0.10 median drop and a 0.65
  fallback; these were policy choices, not validated cut-points (`DEC-SELECT-06`). The gate was
  removed with readiness (`DEC-READINESS-25`).
- **ASSUMPTION-35** — selection tax metadata (axial/systemic/skill/ROM) is ordinal and
  config-authoritative; unknown metadata blocks a “less taxing” claim (`DEC-SELECT-06`).
- **ASSUMPTION-36** — the technique throttle's 90% load cap and RIR-3 floor are design
  choices, not measured thresholds. They match the scheduled-deload load step and the top of
  the `DEC-RIR-02` effort window. The throttle is user-declared, one session at a time
  (`DEC-TECH-01`, `docs/technical/methodology/TECHNIQUE-THROTTLE.md`); it is not an evidence-based dose.
- **ASSUMPTION-37** — the e1RM plausibility advisory's reference window (28 days), minimum
  sample (3 working sets) and excess bound (5%) are design choices, not validated cut-points.
  5% is chosen because it is roughly one rep at RIR 2 on a five-rep set, i.e. the scale of
  ordinary set-to-set noise. The advisory changes no load (`DEC-E1RM-PLAUS-01`).
- **ASSUMPTION-33** — the under-MEV accessory progression uses a three-week window and one-set
  increments; the MEV landmarks remain coaching defaults, not measured thresholds
  (`DEC-VOLUME-03`).
- **ASSUMPTION-32** — the six-week scheduled-deload interval and its 10% load / one-set / one-RIR
  prescription are broad coaching defaults, not a measured optimum (`DEC-PROGRAMME-05`).
- **ASSUMPTION-31** — the MEV/MAV/MRV landmarks and the seven-day MRV window are broad
  coaching defaults, not measured individual thresholds (`DEC-VOLUME-02`).
- **ASSUMPTION-30** — the continuity calibration minimums (5 returns/band, 12 total), 0.15
  bootstrap-width ceiling, 0.85 lower bound and 365-day cap are transparent defaults, not
  validated (`DEC-CONTINUITY-03`).
- **ASSUMPTION-29** — *(historical)* the exercise-selection weights and 28-day rotation window
  were transparent defaults, not validated (`DEC-SELECT-01`). The readiness, rotation and
  preference weights were retired (`DEC-READINESS-25`, `DEC-RESOLVER-10`); the 0.15 injury
  penalty remains a transparent default.
- **ASSUMPTION-28** — the fixed 42-day/4-day half-lives and the 8-observation/28-day minimums
  for the strength shadow model are assumptions, not fitted findings; the model never changes a
  load (`DEC-FFM-01`).
- **ASSUMPTION-27** — the 21-day grace, 1%/week decay and 10% cap for an old e1RM are
  transparent defaults, not a validated detraining rate (`DEC-E1RM-DECAY-01`).
- **ASSUMPTION-26** — the e1RM correction minimum (3 tests), 95% bootstrap CI, ±10%
  bound and median-ratio estimator are assumptions, not validated; the correction is disabled
  in config if the evidence is ambiguous (`DEC-E1RM-CAL-02`).
- **ASSUMPTION-25** — the per-lift performance weights (e1RM 0.20, RIR 0.15, velocity 0.15),
  the renormalisation and the `-0.15` trigger are transparent defaults, not validated; the
  adjustment can only lower a load by one step, and only when e1RM or VBT corroborates it
  (`DEC-LIFT-READY-02`, `docs/technical/readiness/LIFT-ADJUSTMENT.md`).
- **ASSUMPTION-24** — the recent-stress decay constants (48 h half-life, 6/3 decayed
  hard-set thresholds, 48 h warning window) are transparent defaults, not validated
  parameters. The indicator is advisory and never changes a load (`DEC-STRESS-01`).
- **ASSUMPTION-10** — the injury-to-exercise link is an **exposure** map (direct weight 2,
  indirect 1), not a causal claim. It says which lifts load a region, not which lift caused an
  injury or which one prevents recurrence.
- **ASSUMPTION-07** — the continuity thresholds (14/28/56 days and their load/RIR changes) are
  adapted from detraining studies but are not measured cut-points (`DEC-CONTINUITY-01`).
- **ASSUMPTION-03** — RIR-adjusted e1RM is an approximation.
- **ASSUMPTION-04** — plank/carry values in the reps column are seconds. Strongly implied by
  the magnitudes; no schema states it.
- **ASSUMPTION-39** — the weekly spinal cap counts the low-bar competition squat at cost 1 and leaves the SSB/high-bar squats outside by explicit exercise identity. The taxonomy has no bar-position field, so this is a scope classification, not a measurement; the cap itself was raised from 3 to 6 by `DEC-SPINE-05`. The evidence ranks the variants (low-bar > high-bar > SSB in forward lean and erector demand), but does not measure lumbar load.

- **ASSUMPTION-40** — the proposed volume budget's default weekly target is the six-session template average (51 targeted + 6 untargeted sets, 57 total), not a landmark value. It keeps a normal week unchanged; changing it is a programme decision (`docs/archive/VOLUME-MODULATION-PLAN.md`).
- **ASSUMPTION-41** — the 30-set total cap and the per-pattern caps are fatigue-management choices, not measured maxima; the existing time estimate remains the practical limit.
- **ASSUMPTION-42** — safety and recovery removals (deload, spinal trim, constraints, injury ceiling) lower the effective weekly target; they do not lower the session cap or the MRV ceiling. Only scheduling shortfalls are reallocated.
- **ASSUMPTION-43** — the budget uses the ISO week and creates no cross-week debt.
- **ASSUMPTION-44** — automatic top-ups are accessory-only; main-lift top-ups are opt-in.
- **ASSUMPTION-45** — the proposed volume budget projects future sessions at template sets; the projection is recomputed on every build and is not a stored plan (`docs/archive/VOLUME-MODULATION-PLAN.md`).
- **ASSUMPTION-46** — the Settings range for the spinal cap (0–12) and per-exercise costs (0–5) is a guardrail, not a measured bound; values outside it require a config edit (`DEC-SPINE-06`, `docs/archive/VOLUME-MODULATION-PLAN.md`).
- **ASSUMPTION-47** — cross-group compensation weights are inverse-similarity heuristics (squat and hinge similar, squat and bench less so) with a floor, not measured set equivalence; the mode is opt-in and `preserve` is the default (`docs/archive/VOLUME-MODULATION-PLAN.md`).
- **ASSUMPTION-48** — the compensation slot pool (`dumbbell_bench_press`, `rdl`) and the similarity matrix are design heuristics, not measured equivalence; the slot is non-essential and the main lift stays in `preserve` (`docs/archive/VOLUME-MODULATION-PLAN.md` §4.2).
- **ASSUMPTION-49** — the reduce floor default (two sets) is a coaching assumption, configurable, not a measured minimum; the capped main lift stays in the session at its floor, and a filled group may therefore finish a set or two over its effective target.

- **ASSUMPTION-51** — the exposure windows (acute 7 days, chronic the preceding 28), the 8-session and 80 % RIR-coverage minimums and the high-ratio threshold of 1.3 are design choices, not measured cut-points. The ratio is ACWR-shaped and contested; it is descriptive and the trim is off by default (`DEC-EXPOSURE-02`, `LIM-56`).

- **ASSUMPTION-52** — the exposure trim caps (1 set per item, 2 sets per session, floor 1 working set, non-essential accessories only) are coaching guardrails, not measured maxima.

- **ASSUMPTION-53** — the substitution caps (one per slot, one per session) and the priority order injury > exposure > substitution are design choices; no trial compares them.

- **ASSUMPTION-54** — a VBT residual needs at least 5 comparable observations and the lift-scoped calibration target; this is a precision guard for a measured mean velocity, not a validated fatigue threshold.

- **ASSUMPTION-57** — the Phase 6 gate thresholds (84-day window, ≥ 56 days of shadow records, ≥ 10 exposure evaluations, ≥ 3 high-signal days, no trim/substitution conflict) decide only whether a review is substantive. They never enable a behaviour; the report always returns `activation_allowed: false` (`DEC-SHADOW-01`).

- **ASSUMPTION-56** — the Part B sufficiency gates (≥ 5 comparable observations for a signal; ≥ 20 per lift over ≥ 8 weeks on two lifts, with an estimated residual spread, for evaluation) and the 84-day comparison window are precision guards, not validated thresholds. Nothing may use a residual until the evaluation gate is met (`DEC-RESIDUAL-01`).

- **ASSUMPTION-55** — the Part D advisory thresholds (low exposure below 0.7 for two weeks; a positive residual above its own spread) are display heuristics and never change a prescription.

- **ASSUMPTION-58** — the VBT load–velocity profile's minimal-velocity anchors (family table, default 0.20 m/s) are literature-typical display values, not estimates from this athlete's data. They place the display-only "VBT e1RM" marker; no load, target or rule reads them (`DEC-VBT-08`).

- **ASSUMPTION-59** — the persistence follow-up gates (β ≥ 0.3 with a 95 % interval lower bound > 0; ≥ 50 pairs; ≥ 20 distinct current sessions; ≥ 4 exercises with ≥ 3 pairs; P2 estimated only at ≥ 20 triplets) are usefulness and precision bars fixed before the run, not measured cut-points. One look; a positive authorises a descriptive sentence only. Pre-registered in `docs/PERFORMANCE-PERSISTENCE-PLAN.md`.

- **ASSUMPTION-60** — the injury-preference weights (`config/injury-preference.v1.yaml`) map each region to demand dimensions by reviewed judgement, and unknown demand is valued at 0.5. They are an ordinal ordering assumption, not measured risk coefficients; the demand catalogue is provisional and the link map is mechanical (`DEC-RESOLVER-40`, `LIM-80`).

- **ASSUMPTION-61** — an irritant link is a judgement, not a measurement: "this lift provokes that region by position" is classified from the athlete's report, not a measured property; the exclusion is ungraded (any active reading, unlike the mild/full load tiers); and an irritants-only region is accepted although, having no exposure, it can never earn a review certificate. First entry: `competition_squat` → `shoulder` (2026-12-12, `DEC-INJURY-10`).

- **ASSUMPTION-58** — the Phase 0 decision thresholds (10-percentage-point risk difference, OR > 1 with a CI excluding 1, 0.5-MAD next-session shift, 40 % channel agreement with kappa ≥ 0.10, a 5–40 % trigger rate, and 20 session-lifts with 15 trigger sets) are usefulness bars fixed before the analysis, not measured cut-points; the 8-pair H2 floor is an implementation guard. They are pre-registered in `docs/PERFORMANCE-CARRYOVER-PHASE0.md`, and the result may not be re-read against a different rule.

- **ASSUMPTION-50** — the knee-flexion landmarks (MEV 3 / MAV 4–8 / MRV 10), the 6-set weekly target, the 4-set session cap and the 63-set weekly total are coaching estimates chosen to fit the two-exposure template, not measurements; MEV 3 is a maintenance floor, not a validated minimum (`docs/archive/VOLUME-MODULATION-PLAN.md` §13, `DEC-KNEEFLEX-01`).

- **ASSUMPTION-38** — historically a session was assumed to be one calendar date; unverifiable without timestamps. Superseded 2026-11-01 by the training-day model (`DEC-SESSION-03`): same-date fragments are grouped, while the plan remains one per day.

## E. What these checks deliberately did not do

- They did not invent targets. No velocity range, RIR band or load increment here is sourced
  from the literature as "correct for this athlete"; all of it is calibrated from data or left
  as config awaiting the user.
- They did not use any source to override the programme. Where the literature and the
  programme disagree (e.g. ACWR), the programme's intent is kept as product behaviour and the
  metric is demoted to advisory.

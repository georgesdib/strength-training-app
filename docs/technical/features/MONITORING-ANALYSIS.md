# Monitoring analysis

Read-only exploratory analysis of training dose, lagged associations and calibration
transparency. It is deliberately descriptive. It does not change a prescription, calibration
factor, volume target, or recommendation.

## Entry points

- **Performance -> Monitoring analysis** in the web UI: explicit Run analysis, optional
  as-of date, global session-dose chart, a per-exercise dose chart for the selected
  association exercise, two lagged scatter charts, supporting tables and calibration
  transparency. Each chart shows labelled axes and legends and can be opened larger.
- **Settings -> Monitoring & reports**: a collapsed, read-only inventory of effective
  monitoring, calibration, prescription and volume parameters, with search, group filters and
  canonical/local/default/code provenance.
- The standalone CLI is tools/monitoring_analysis.py.
- GET /api/monitoring-analysis?as_of=YYYY-MM-DD.

Both the API and CLI call strength_coach.features.monitoring_analysis.build_analysis. The
HTTP server does not invoke the CLI.

## What it reports

- session-level working sets, hard sets, tonnage and session load where available;
- tonnage is null with an explicit status when no working sets or no tonnage values exist;
  a genuine recorded zero remains 0;
- hard sets and session load versus the next session-best raw e1RM for the same exact exercise;
- sample size and an explicit insufficient or no_variation status when a correlation
  cannot be calculated;
- coverage and missingness counts;
- measured-test calibration observations, prior raw estimates and the factor/CI available as
  of the selected report date, including the calibration context date for every row.

## Configuring relative-strength pairs

The Performance view lists only explicitly configured pairs; it is not an exhaustive lift
catalogue. User changes are written to the git-ignored
`config/strength-relationships.local.yaml` overlay; the canonical YAML remains reviewed and
unchanged. The loader merges local additions, full-object edits and tombstones over the
canonical pairs.

The Performance panel supports add, edit, delete and reset with full server-side validation
against the taxonomy and merged configuration. Edits replace the full local object; membership
is immutable. Every write is atomic and requires the current configuration revision. Reset is
shown only for a canonical pair with a local override; a locally added pair is deleted instead.
Locally hidden canonical pairs can be restored from the panel.

A stale revision returns 409. The UI explains that the configuration changed elsewhere,
offers a Reload configuration action and never automatically replays the failed write; the
user reviews the refreshed revision and retries explicitly. If the reload itself fails, the UI
shows that the latest configuration could not be retrieved, clears the stale in-memory
configuration, disables additions and keeps a one-click retry action. Additions are disabled
until the relationship configuration and its revision load successfully.

Every successful write to an existing local overlay first creates an exact-byte backup under
`data/config-backups/`. Backup filenames are timestamped and collision-safe; the 20 most recent
backups are retained. If the backup cannot be created, the write is aborted and the previous
overlay is left unchanged. The canonical relationship YAML is never backed up or modified by
this path.

A pair is accepted only when:

- numerator and denominator are distinct, known exercises;
- both sides support a formula-derived e1RM;
- the pair is not already configured;
- the relationship type is one of `variant_to_main`, `accessory_to_main`,
  `equipment_variant` or `range_variant`;
- `max_gap_days` is positive;
- `max_age_days` is at least `max_gap_days`;
- `min_observations` is at least 2;
- descriptive-only notes are present.

The config write is atomic. Adding or editing a pair does not change eligibility rules,
calibration, prescriptions or any ratio calculation; it only makes another descriptive pair
visible. Deleting a pair writes a local tombstone when the source is canonical.

## Interpretation

These are exploratory observational associations. They do not establish causation, validate a
predictive model, or identify an optimal training prescription. Training dose and performance
are affected by confounding factors, and historical associations are not validated individual
response estimates.

The analysis does not influence normal application behaviour, prescriptions, calibration or
volume policy.

## Calibration semantics

A measured-test row describes the historical test and its strictly prior raw formula estimate.
The calibration factor and confidence interval shown on that row are the state available as of
the report's selected date, not necessarily the state that existed on the test date. Historical
factor snapshots are not reconstructed; the response says this explicitly.

Protocol and equipment are reported as unknown because the current tables do not store them.
That is a design choice, not a backlog item: measured-test protocol/equipment capture is out of
scope (LIM-59, closed 2026-11-06) and would need a separately approved schema enhancement.

## Reproducibility and privacy

The analysis endpoint opens a dedicated SQLite connection with mode=ro and query_only=ON.
The response includes the analysis version, seed, selected as_of date and a database
fingerprint. It does not expose a filesystem path. The CLI defaults to
private/docs/MONITORING-ANALYSIS.md; that path is git-ignored and personal output must not be
committed.

## Limitations

- Associations are descriptive, not causal or predictive.
- Small samples and missing feedback often make an association unavailable.
- Calibration factor/CI is current-as-of, not a historical snapshot.
- Protocol/equipment provenance is unavailable by design (LIM-59, closed 2026-11-06).

## Phase 5A review — closed 2026-12-18 without Phase 5B

**Gate outcome: C — close Phase 5A without Phase 5B.** The owner treated 2026-12-18 as the
finish instead of the planned 2027-01-22 review. Phase 5B is retired. No monitoring parameter,
threshold, calibration factor or prescription behaviour changed.

**Evidence base.** Seven weeks of observation (2026-10-30 to 2026-12-18).

- 15 completed sessions (3 Nov–16 Dec), each with sRPE and duration; the latest productivity
  value is present for 14 of 15 sessions. The 28 stored feedback rows include earlier
  append-only versions; the latest row per session is the record.
- 185 working sets: RIR known for 185/185, load and tonnage for 181/185, and per-rep velocity
  for 58 working sets (56 rep-event batches).
- 0 counted measured tests: `e1rm tests-needed` reports 0/3 for each of the seven main lifts
  and the measurement table has no 1RM/3RM/5RM rows.
- 0 structured power quality-stop events; no capture path exists.
- No pre-registered protocol was found. The review is therefore retrospective, not a
  pre-registered confirmatory validation.

**Evidence classes.** No metric is supported. *Provisionally supported* means a directly
captured descriptive measure with adequate coverage; it is not a validation for prediction or
prescription. *Insufficient evidence* means the window or sample cannot support a reliability
or validity judgment. *Not validated* means a calibration or accuracy claim has no measured or
independent validation. *Not applicable* means the metric is not computable from current data.

| ID | Metric | Class | Rationale |
|---|---|---|---|
| A1.1 | Completed working sets | Provisionally supported | Direct count from 185 working-set rows; no reliability or independent validation. |
| A1.2 | Completed repetitions | Provisionally supported | Derived from the same working sets; timed sets excluded; no validation. |
| A1.3 | Exercise tonnage | Provisionally supported | Load and tonnage present for 181/185 working sets; within-exercise comparability only. |
| A1.4 | Session tonnage (optional) | Provisionally supported | Direct sum with 181/185 coverage; optional and exercise-mix dependent. |
| A1.5 | Hard sets | Provisionally supported | RIR present for 185/185 working sets; self-report error not measured. |
| A1.6 | Near-failure sets | Provisionally supported | Same RIR data as A1.5; no reliability evidence. |
| A1.7 | Pattern distribution | Provisionally supported | Taxonomy/config classification; counts direct; no independent validation. |
| A2.1 | Load-base e1RM | Not validated | Formula and calibration load base; 0 measured tests; accuracy not established. |
| A2.2 | Relative intensity (set) | Not validated | Uses the unvalidated load base; intensity bands are display assumptions. |
| A2.3 | Relative-intensity distribution | Not validated | Depends on A2.2; band cuts are product assumptions. |
| A3.1 | RIR distribution | Provisionally supported | RIR present 185/185; ordinal self-report with no reliability test. |
| A3.2 | RIR coverage | Provisionally supported | Direct coverage count; high coverage does not establish accuracy. |
| A4.1 | Exercise tonnage | Provisionally supported | Duplicate of A1.3; same coverage. |
| B1.1 | Session RPE | Provisionally supported | sRPE present 15/15; timing not captured; no test-retest. |
| B1.2 | Duration | Provisionally supported | Duration present 15/15; source and measurement not independently validated. |
| B1.3 | Session load | Provisionally supported | sRPE x duration available for 15 sessions; internal-load construct unvalidated. |
| C1.1 | Recent reference e1RM | Not validated | Raw formula estimate; no measured tests; short window. |
| C1.2 | Best recent performance e1RM | Not validated | Raw formula estimate; accuracy not validated. |
| C1.3 | Personal best estimate | Not validated | All-time formula estimate; no validation. |
| C2.1 | Post-session best e1RM | Not validated | Raw formula estimate; no measured criterion. |
| C3.1 | Difference vs recent reference (kg) | Not validated | Difference of two unvalidated estimates. |
| C3.2 | Difference vs recent reference (%) | Not validated | Difference of two unvalidated estimates. |
| C3.3 | Difference data sufficiency | Provisionally supported | Data-sufficiency status is computed; the 3-observation threshold is a product assumption, not confidence. |
| C4.1 | Source set | Provisionally supported | Provenance from the clean set; direct. |
| C5.1 | Exercise identity | Provisionally supported | Taxonomy identity; variant equivalence not independently validated. |
| C6.1 | e1RM observation | Not validated | Formula-derived series; no measured tests. |
| C6.2 | Rolling median | Not validated | Smoother over unvalidated estimates. |
| D1.1 | Relative-strength ratio | Not validated | Ratio of raw estimates; no diagnostic validity; sparse pairs. |
| D1.2 | Ratio dates/gap | Provisionally supported | Dates and gaps are direct observation metadata. |
| D1.3 | Ratio trend | Not validated | Depends on the unvalidated ratio and too few paired observations. |
| E1.1 | Power sets | Provisionally supported | Direct count of power-classified working sets; taxonomy coverage limits. |
| E1.2 | Power repetitions | Provisionally supported | Direct count from the same power sets. |
| E1.3 | Mean velocity change across sets | Insufficient evidence | 58 velocity-bearing working sets; no quality stops; short window. |
| E1.4 | Power quality stop | Insufficient evidence | No structured power quality-stop event recorded; no capture path. |
| E1.5 | Within-set velocity loss | Not applicable | Not computable from mean velocity; explicitly unavailable. |
| F1.1 | Spinal exposures | Insufficient evidence | Ordinal policy/config costs; no validation; short window. |
| F1.2 | Heavy spinal sets | Insufficient evidence | 4-week window and small sample; RIR present but no validation. |
| F1.3 | Axial demand mix | Insufficient evidence | Demand ratings/classification; no validation. |
| G1.1 | Productivity | Provisionally supported | Latest feedback has productivity for 14/15 sessions; single subjective item. |
| H1.1 | Feedback completeness | Provisionally supported | Direct completeness check; sRPE and duration 15/15, productivity 14/15. |
| H2.1 | Comparable-session summary | Insufficient evidence | Too few comparable sessions and no pre-registered comparison. |

**Gate decision.** Recorded as DEC-MON-05. Monitoring remains descriptive and provisional; no
monitoring change is approved. Reopening a validation requires a new owner decision, a
pre-registered protocol and adequate measured tests. On 2026-12-19 the owner accepted the
provisional state and closed LIM-61: validation is not pursued, and monitoring remains descriptive
and provisional. The app's phase inventory now carries the 2026-12-18 closure and sets the review follow-up due
date to that day; recording the decision in the Today follow-up remains the owner's action.

## Design history and metric catalogue

The monitoring system was designed and implemented in October 2026 in Phases 0–4. The design
kept monitoring as separate descriptive measurements, not a composite score, a fatigue model, an
injury predictor or a prescription controller; the raw performance e1RM series stayed separate
from the prescription load base (`DEC-MON-01`), and the ratio, calibration-transparency and
product-assumption limits were recorded before Phase 5A. Phase 5A was the prospective
validation; it closed on 2026-12-18 without Phase 5B (`DEC-MON-05`).

The detailed design rationale, formulas and evidence discussion are retained as a historical
trail:

- [Training monitoring specification](../../design/TRAINING-MONITORING-SPEC.md) — historical detailed definitions and rationale.
- [Training monitoring implementation plan](../../design/TRAINING-MONITORING-IMPLEMENTATION-PLAN.md) — historical implementation record.
- [Monitoring configuration/UI plan](../../design/MONITORING-CONFIG-UI-PLAN.md) — historical configuration/UI plan.

The normative metric catalogue is folded here from that specification at the gate:

| # | Metric | Definition / formula | Inputs | Unit | Eligibility | Missing behaviour | Key flags | Comparability | Known limits | Type | UI | May influence programming? |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| A1.1 | Completed working sets | Count of working clean_set rows in the session, excluding warm-ups and superseded rows | clean_set | sets | Valid session; is_working_set | unknown if no set rows; zero only if a session exists with no working sets and the absence is real | WARMUP_EXCLUDED | Same session only | A "set" is a logged row; a drop set or cluster may be one or several rows by logging convention | D | Summary card 1 | No |
| A1.2 | Completed repetitions | Sum of reps over working sets with reps_unit = reps | clean_set | reps | Working sets only | Exclude timed sets; unknown if no rep-bearing sets | TIMED_SETS_EXCLUDED | Same exercise/session | Partial reps are not captured; a failed rep is not a row | D | Card 1 | No |
| A1.3 | Exercise tonnage | Σ(external_load_kg × reps) over working sets of one exercise | clean_set | kg | Loadable, non-time-based, external/added load present | Sum known sets; report coverage; not_applicable if all undefined | TONNAGE_PARTIAL | **Within exercise only**; not across exercises | Ignores bodyweight, ROM, tempo, mechanics | D | Card 3, per exercise | No |
| A1.4 | Session tonnage (optional) | Sum of A1.3 over exercises | clean_set | kg | At least one tonnage-bearing set | unknown if none; partial otherwise | TONNAGE_PARTIAL | Only sessions with high exercise overlap; never a universal workload | Exercise-mix dependent; bodyweight excluded | D | Advanced only | No |
| A1.5 | Hard sets | Count of working sets with 0 ≤ rir ≤ effort_max_rir (config default 4) | clean_set, exposure config | sets | Working sets with known RIR | If any working set has unknown RIR, report known_hard and unknown_rir; do not call the total 0 | RIR_UNKNOWN | Same exercise/session; weekly comparison via exposure | RIR error; RIR 4 nearly unused locally | D | Card 3 | No |
| A1.6 | Near-failure sets | Count of working sets with rir ≤ 2 | clean_set | sets | Known RIR | Same as A1.5 | RIR_UNKNOWN | Same exercise/session | Not a measure of stimulus; RIR error | D | Card 3 | No |
| A1.7 | Pattern distribution | Count of working sets per volume_target_key(pattern) | clean_set, taxonomy, volume config | sets | Working sets | unknown pattern bucket if taxonomy missing | PATTERN_UNKNOWN | Same pattern grouping as the ledger | Grouping is a config decision, not a measurement | D | Card 3 | No |
| A2.1 | Load-base e1RM | Prescription selector: highest-priority override, else median of eligible set e1RMs in the 28-day robust window, else best usable in 84 days; age-decayed; calibration factor; **strictly before the session** | clean_set, e1rm_override, calibration, decay | kg | Exercise e1rm_applicable; load basis resolvable; eligible set | unknown/unavailable if no eligible estimate | E1RM_STALE, E1RM_OVERRIDE, E1RM_CALIBRATED, E1RM_RECONSTRUCTED | Exact exercise only | Formula error, decay assumption, median is not a max | D | Card 3, details | No (already used by prescription) |
| A2.2 | Relative intensity (set) | load_used_kg / load_base_e1rm_kg | A2.1, set load, load basis, bodyweight | fraction / % | Load base known; set load resolvable; working set; not a warm-up; not a test; e1RM applicable | unknown if either side missing; not_applicable for non-e1RM exercises | RI_NO_DENOM, RI_LOAD_UNKNOWN | **Within exercise and same load basis**; never across exercises | Load base error propagates directly; bodyweight convention | D | Card 3 | No |
| A2.3 | Relative-intensity distribution | Counts of working sets in configured bands (<60%, 60–<70%, 70–<80%, 80–<90%, ≥90%) + unknown count | A2.2 | sets | As A2.2 | Excluded sets are reported, not silently dropped | RI_PARTIAL_COVERAGE | Same exercise | Bands are display bins, not validated thresholds; 80% anchored to ACSM 2026 strength finding | D | Card 3 | No |
| A3.1 | RIR distribution | Counts at RIR 0,1,2,3,4,5, missing, warm-up | clean_set | sets | Working sets; exclude power/test | Missing is its own bin, not zero | RIR_UNKNOWN, RIR_OFF_SCALE | Same exercise/session | Self-report error; ordinal, do not average | D | Card 3 | No |
| A3.2 | RIR coverage | known_RIR_working_sets / working_sets | clean_set | fraction | Working sets | unknown if no working sets | RIR_UNKNOWN | Same session | A high coverage does not mean accurate RIR | D | Card 3, advanced | No |
| A4.1 | Exercise tonnage | Same as A1.3 | — | kg | — | — | — | Within exercise | See A1.3 | D | Card 3 | No |
| B1.1 | Session RPE | Latest non-null srpe for the session, with source and timing | session_feedback, session, workout_session | 1–10 | Session completed | unknown; never 0 | FEEDBACK_LATE, SRPE_IMMEDIATE | Within athlete only | Perceived, not objective; immediate vs 30-min | D | Card 5 | No |
| B1.2 | Duration | Latest non-null duration_min, with source (measured / manual / unavailable) | Same | minutes | Session completed | unknown if absent | DURATION_MANUAL | Within athlete only | Manual may include idle time; imported rows have no clock | D | Card 5 | No |
| B1.3 | Session load | srpe × duration_min | B1.1, B1.2 | AU | Both known | unknown if either missing; never 0 | SESSION_LOAD_UNKNOWN, FEEDBACK_LATE | Within athlete, same feedback protocol | Internal load, not physiological stress; arbitrary units | D | Card 5 | No |
| C1.1 | Recent reference e1RM | Median of the last 3 eligible per-session best **raw** e1RM observations strictly before the session, each within 84 days | clean_set | kg | ok session bests only; same exercise; each observation within 84 days; raw formula only | unavailable if none; single_prior if 1; limited if 2; never a historical maximum presented as typical | E1RM_REFERENCE_SPARSE, E1RM_DEGRADED | Exact exercise only | Raw Epley/Epley+RIR; no age decay or calibration factor; systematic formula bias may remain | D | Card 2 | No |
| C1.2 | Best recent performance e1RM | Highest eligible per-session best **raw** e1RM in the 84 days before the session | clean_set | kg | ok, same exercise, within 84 days; raw formula only | unavailable if none | E1RM_DEGRADED | Exact exercise only | Raw estimate; a maximum selected from more sets than today is not a typical baseline | D | Card 2, details | No |
| C1.3 | Personal best estimate | Highest eligible per-session best **raw** e1RM all time | clean_set | kg | ok, same exercise; raw formula only | unavailable if none | E1RM_DEGRADED | Exact exercise only | Raw estimate; all-time best may be old or from a different rep range; PR display only | D | Card 2, details | No |
| C2.1 | Post-session best e1RM | Highest eligible set-level **raw** e1RM in the current session | clean_set | kg | ok only for the headline; degraded display only; current session; same exercise; raw formula only | unavailable if none | E1RM_POST_MISSING, E1RM_DEGRADED | Exact exercise only | Raw best-of-set max; fatigue/back-off selection; a single-set estimate is noisy | D | Card 2 | No |
| C3.1 | Difference vs recent reference (kg) | post_best − recent_reference (both raw) | C1.1, C2.1 | kg | both ok and recent_reference has ≥2 observations | unavailable/insufficient if either missing, degraded or <2 | E1RM_DIFFERENCE_INSUFFICIENT_OBS, E1RM_DIFFERENCE_INSUFFICIENT_QUALITY | Same exercise, same raw method | A descriptive difference of raw estimates; not a measured change, not significance, not adaptation; 2 observations is limited | D | Card 2 | No |
| C3.2 | Difference vs recent reference (%) | 100 × (post_best − recent_reference) / recent_reference | C1.1, C2.1 | % | same as C3.1; recent_reference > 0 | unavailable | same | Same | No threshold; do not classify as clear/meaningful/within typical; measurement error not established | D | Card 2 | No |
| C3.3 | Difference data sufficiency | descriptive / limited / single_prior / insufficient_quality / unavailable | C1.1, C2.1 | status | derived from C1.1 count and C2.1 quality | status only, never a substitute value | E1RM_REFERENCE_SPARSE, E1RM_DIFFERENCE_INSUFFICIENT_QUALITY | Same exercise | Data sufficiency is not statistical confidence; single_prior shows no difference | D | Card 2 badge | No |
| C4.1 | Source set | The set_id, load, reps, RIR, exercise, method, quality, flags of the post estimate | clean_set | row | C2.1 known | unknown | E1RM_DEGRADED | Same exercise | One set can be an outlier | D | Expandable details | No |
| C5.1 | Exercise identity | Exact exercise_id, with display and documented equivalence | taxonomy | id | — | unknown if unresolved | IDENTITY_EQUIVALENT | Exact only, except documented history equivalence | Variant differences are real | D | Card 2/3 | No |
| C6.1 | e1RM observation | Per-session best eligible e1RM for one exercise | clean_set | kg | ok sets only for the primary series; degraded points shown separately | Gap, not interpolation | E1RM_DEGRADED | Exact exercise | Selection of best set; sparse | D | Performance view | No |
| C6.2 | Rolling median | Median of the last 3 observations (configurable) | C6.1 | kg | ≥3 observations | No line below 3; points only | SPARSE_SERIES | Exact exercise | Descriptive smoother, not a model | D | Performance view | No |
| D1.1 | Relative-strength ratio | 100 × latest_raw_e1RM(numerator) / latest_raw_e1RM(denominator) | C6.1 for both, config relationship | % | Both ok; latest eligible per-session best per side; **≥2 eligible observations per side**; date gap ≤ configured; both within max age | unavailable if either missing, stale, degraded or <2 observations | RATIO_GAP, RATIO_SPARSE, RATIO_ONE_SIDED | Explicitly configured pair only | Ratio of two noisy estimates; latest observation can be unrepresentative; no diagnostic validity | D | Performance view; max 2 on summary | No |
| D1.2 | Ratio dates/gap | Numerator date, denominator date, absolute gap | C6.1 | days | As D1.1 | unknown | RATIO_GAP | Same pair | A large gap makes the ratio historical, not current | D | Ratio detail | No |
| D1.3 | Ratio trend | Paired observations over time; no interpolation | D1.1 | % | ≥2 paired observations for a line; ≥5 for a change statement | Points only if sparse | SPARSE_SERIES | Same pair | Selection and measurement drift | D | Performance view | No |
| E1.1 | Power sets | Count of working sets on power-classified exercises (pattern == power_jump) | clean_set, taxonomy | sets | Power-classified exercise | unknown if classification missing; zero is valid if classification is complete | POWER_CLASS_UNKNOWN | Same exercise/session | Taxonomy coverage; Olympic lifts absent | D | Card 4 | No |
| E1.2 | Power repetitions | Sum of reps on power sets | clean_set | reps | Power sets | As E1.1 | — | Same exercise | Reps are not a quality measure | D | Card 4 | No |
| E1.3 | Mean velocity change across sets | 100 × (last_set_mean_velocity − first_set_mean_velocity) / first_set_mean_velocity for the same exercise and load | clean_set | % | ≥2 power sets, same exercise and load, velocity_present | unavailable if not measurable | POWER_VELOCITY_PARTIAL | Same exercise/load/equipment | Descriptive only; rest, technique, readiness, noise and execution can change mean velocity; not power quality or within-set loss | D | Card 4 | No |
| E1.4 | Power quality stop | Whether the athlete recorded a quality stop (height/technique/velocity drop) | workout_event payload or explicit flag | yes/no/not recorded | Power set | unknown; never inferred from velocity | POWER_QUALITY_UNRECORDED | Same exercise | Current prescription has text, not a structured event | D | Card 4 | No |
| E1.5 | Within-set velocity loss | Not computable from a mean | — | — | — | unavailable | VELOCITY_LOSS_UNAVAILABLE | — | A mean has no within-set variance | D | "Not available" | No |
| F1.1 | Spinal exposures | Per (session, exercise) effective ordinal cost from weekly_spinal_costs | clean_set, rule params, taxonomy | ordinal units | Working sets on high_fatigue_spinal exercises | zero if none and sets are present; unknown if no sets | SPINAL_UNRATED | Same rule/config; weekly ledger | Ordinal, not load; policy factors are assumptions | D | Card 4 | No |
| F1.2 | Heavy spinal sets | Working sets on high_fatigue_spinal exercises with rir ≤ 1, last 4 weeks | features/heavy_spinal | sets | Known RIR | unknown if RIR missing | RIR_UNKNOWN | Same window as the advisory | Context only; no cap effect | D | Card 4 / weekly | No |
| F1.3 | Axial demand mix | Counts of working sets by axial_spinal level (high/moderate/low/unknown) | features/demands | sets | Working sets | unknown count is explicit | SPINAL_UNRATED | Same dimension only | Qualitative; unknown ≠ low | D | Card 4, advanced | No |
| G1.1 | Productivity | Single optional item: 1–5 | session_feedback.productivity (new) | 1–5 | Session completed | unknown if skipped; never 0 | PRODUCTIVITY_NOT_RECORDED | Within athlete only | Single item, unvalidated; subjective | D | Card 5 | No |
| H1.1 | Feedback completeness | Which of sRPE, duration, productivity are present | Same | booleans | Session completed | unknown | — | Same session | — | D | Card 5 | No |
| H2.1 | Comparable-session summary | Median of a metric over up to 5 prior comparable sessions | clean_set, session type, main lifts | metric unit | Comparability rule (§10.3) | unavailable if <3 comparable sessions | COMPARISON_WITHHELD | Same session type + common main lift + no deload/minimum/technique | Still observational; exercise mix varies | D | Card 6 | No |

Product assumptions PA-01–PA-16 remain product assumptions in the historical specification; none
became a validated threshold. No monitoring metric became predictive or gained influence over
programming.

## Related

- [Training monitoring specification](../../design/TRAINING-MONITORING-SPEC.md)
- [Web UI](WEB-UI.md)
- [Limitations register](../reference/LIMITATIONS-REGISTER.md)
- [Data model](../architecture/DATA-MODEL.md)
- **Decisions:** [DECISIONS.md](../decisions/DECISIONS.md)
- **Open questions:** [OPEN-QUESTIONS.md](../reference/OPEN-QUESTIONS.md)
- **Roadmap:** [ROADMAP.md](../../../ROADMAP.md)

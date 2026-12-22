# DATA MODEL

Storage: one SQLite file (`data/coach.db`), written through numbered migrations in
`strength_coach/store/migrations/`. Computation is done in pandas; SQLite holds state.

Rules that apply to every table: `created_at` is set by the store, never by caller;
artifacts are **append-only** (a correction inserts a new row and sets `supersedes_id`);
every row that came from a CSV keeps `source_row` so an error is traceable to a line.

---

## 1. `raw_row` — untouched intake

| column | type | notes |
|---|---|---|
| raw_id | INTEGER PK | |
| table_name | TEXT | `training` \| `readiness` |
| source_row | INTEGER | 1-based line in the CSV |
| file_sha256 | TEXT | which import produced it |
| payload | TEXT | the row as JSON, verbatim |

Nothing is ever deleted. `(null)` dates live here permanently. A cumulative re-export reuses
the existing raw row when its canonical payload is identical; duplicates *within* one file
still get separate rows (`DEC-IMPORT-01`, DQ-DUP-01).

## 2. `clean_set` — canonical training record

One row per *set*, not per exercise or session.

| column | type | notes |
|---|---|---|
| set_id | INTEGER PK | |
| raw_id | INTEGER FK | traceability |
| session_id | TEXT FK | e.g. `<YYYY-MM-DD>` |
| occurred_on | DATE | parsed; null dates are quarantined (see §4) |
| exercise_id | TEXT | canonical id from taxonomy |
| raw_exercise | TEXT | as logged |
| load_kg | REAL | normalised to kg |
| load_basis | TEXT | `external` \| `bodyweight_total` \| `added` \| `unknown` |
| external_load_kg | REAL | what was actually added; 0 for pure bodyweight |
| reps | INTEGER | |
| reps_unit | TEXT | `reps` \| `seconds` |
| rir | INTEGER | null when missing |
| rir_source | TEXT | `logged` \| `logged_warmup` (DEC-RIR-01) \| `assumed_default` \| `missing` |
| velocity_mps | REAL | null when device unused |
| velocity_present | INTEGER | 0/1 — one flag for the whole telemetry block; a `0.000000` reading is *absent*, not zero (DQ-SENT-01) |
| power_w | REAL | null |
| rom_mm | REAL | null |
| tut_s | REAL | null |
| form_score | INTEGER | **retired** (migration 0034): historical per-set Form was backfilled to `session_form_rating`; source remains in `raw_row.payload` |
| tonnage_kg | REAL | null when `load_basis != external` or `reps_unit = seconds` |
| is_working_set | INTEGER | excludes warm-up ramps |
| flags | TEXT | JSON list: `REPS_TYPO`, `LOAD_AMBIGUOUS`, `SECONDS_NOT_REPS`… |

`tonnage_kg` is deliberately nullable: `weight × reps` on a plank or a pull-up is
meaningless and must not be summed.

## 3. `session` — reconstructed

| column | type | notes |
|---|---|---|
| session_id | TEXT PK | date-based |
| occurred_on | DATE | |
| workout_label | TEXT | `Sheiko` \| `Freestyle` \| `Template` — provenance for rotation |
| set_count | INTEGER | |
| exercise_count | INTEGER | |
| main_lifts | TEXT | JSON list of canonical ids |
| working_set_count | INTEGER | working sets only (DEC-RIR-01 excludes warm-ups) |
| session_type | TEXT | `squat` \| `hinge` \| `bench_squat` \| `bench_hinge` \| `unknown` |
| tonnage_kg | REAL | sum of non-null `tonnage_kg` |
| duration_min | REAL | null by default; measured for live workouts, unavailable for imported rows |
| duration_basis | TEXT | `measured` \| `unavailable` |
| flags | TEXT | `POSSIBLE_DOUBLE_SESSION`, `NO_MAIN_LIFT`, … |

A `session` row is a **fragment**, not necessarily the whole training day. The training-day
model (`DEC-SESSION-03`, [`TRAINING-DAY-MODEL.md`](../features/TRAINING-DAY-MODEL.md)) allows multiple
fragments on one `occurred_on` date and groups them virtually by date. Attendance, the weekly
budget and scheduling count training days; e1RM uses one day-level observation. A day may
contain more than one fragment, but only one fragment is active at a time.

## 3b. `high_intensity_exposure` — near-max work outside volume

| column | notes |
|---|---|
| exposure_id PK | UUID |
| performed_on | date |
| kind | `test` \| `max_attempt` \| `competition` \| `unplanned` \| `other` |
| exercise_id | nullable for mixed/unknown events |
| session_id / set_id | optional link to an already-counted set; never double-counted |
| region_load | `upper` \| `lower` \| `axial` \| `mixed` \| `unknown` |
| intensity_class | `near_max` \| `high` \| `moderate` \| `unknown` |
| axial_cost | existing taxonomy `spinal_cost` where available |
| novelty | `familiar` \| `novel` \| `unknown` |
| test_type | `1RM` \| `3RM` \| `5RM` \| `other`; tests only |
| source | `test_record` \| `set_link` \| `manual` |
| source_id / supersedes_id | idempotency and append-only correction |
| note | optional |

This table is not part of the volume ledger. Tests auto-create a `test_record` exposure; a
set-linked PR stays in volume and uses the exposure only for the recovery guard.

## 3c. `prescription_modifier` — modifier provenance

| column | notes |
|---|---|
| modifier_id PK | UUID |
| prescription_id | stored prescription |
| modifier_key | `MOD-FAT-001`, `MOD-GAP-001`, `MOD-DELOAD-001`, `MOD-VOL-001/002`, `MOD-SELECT-001`, `MOD-MIN-001` |
| applied_on | date |
| detail_json | before/after and reason references |
| created_at | timestamp |

Append-only. Provenance only; it does not change a prescription. CLI `run` records it after
storing a prescription. The web start-workout path now stores the committed plan as a
prescription and records the same provenance in the same transaction.

## 3d. `illness_event` — append-only illness episodes

| column | notes |
|---|---|
| event_id PK | UUID |
| on_date | date the event was recorded |
| kind | `start` or `end`; the latest event at or before a date decides the state |
| note | optional |
| created_at | timestamp |

Append-only. An episode does not expire at midnight; the athlete ends it. While active it drives
the illness coaching cue and requires an explicit plan choice (`MOD-ILL-001`). It is not a
readiness input (the score is retired) and changes a plan only through that explicit choice. The
old display-only context flags are gone.

## 3e. `volume_exemption` — safety cuts that lower the weekly target

| column | notes |
|---|---|
| exemption_id PK | autoincrement |
| prescription_id | stored prescription that made the cut |
| effective_on | date of the cut |
| pattern | ledger group (squat, hinge, horizontal_push, ...) |
| sets | positive integer removed |
| source | `MOD-FAT-001`, `MOD-DELOAD-001`, `MOD-SPINE-001` or `CONSTRAINT` |
| recorded_at | timestamp |

Append-only. The weekly volume budget must not re-add volume that readiness, deload, a spinal
trim or a constraint removed (`DEC-VOLUME-06`). The prescription table has no notes column, so
the amount and its source live here. A missed session has no prescription and therefore no row;
the budget reallocates only scheduling shortfalls, never safety cuts.

## 4. Quarantine

`raw_row` rows that cannot be placed (rows with a null date) stay in `raw_row` and get a
`quarantine` row with a reason. They are counted in the run report. They are never
silently dropped, because doing so hid exactly 8 false `RIR 0` bench violations and 6 for
trap bar.

| column | type | notes |
|---|---|---|
| quarantine_id | INTEGER PK | |
| raw_id | INTEGER FK | the line that could not be placed |
| reason | TEXT | `null_date` \| `unknown_exercise` |
| created_at | TEXT | set by the store |

## 5. `readiness_day` — **retired, history only**

> **Retired 2026-12-06** (`DEC-READINESS-25`). The daily readiness subsystem was removed from
> the training decision path and then from capture: no form, route, importer, query or rule
> reads it. The tables in §5–§5.3a remain read-only so historical rows stay readable; nothing
> writes or deletes them. The live statement is [`docs/READINESS.md`](../../archive/readiness/READINESS.md).

| column | notes |
|---|---|
| on_date PK | |
| sleep, energy, mood, soreness, stress | 1–5, higher better, null when absent |
| nutrition, hydration | legacy columns: no longer accepted or imported (`DEC-READINESS-20`); historical values are preserved, not read |
| fat_pct | legacy column: no longer accepted or imported (`DEC-MEASURE-02`); body fat lives in `measurement.body_fat_pct` |
| squat_readiness, bench_readiness, deadlift_adjustment | 1–5 or null (legacy calibration labels) |
| hrv_ms, rhr_bpm, bodyweight_kg, grip_strength_kg | null when 0 sentinel |
| wearable_score | 0–100 device-computed readiness; null when absent; 0 is a valid worst score |
| merge_note | JSON: which duplicate rows were considered and why one won |

Duplicate-readiness merge rule was DQ-RD-01: most-complete row, ties to the latest
(`DEC-READINESS-01`). Its implementation, `ingest/readiness.py`, was deleted with the
retirement, so the imported rows are read by nothing. The `composite`/`composite_basis`
columns were removed by migration 0050: no export column fed them and no score used them.

### 5.1 `readiness_entry` (append-only)

| column | notes |
|---|---|
| entry_id PK | opaque id |
| on_date | the day the reading describes |
| field | any enabled metric in the effective readiness registry, plus `bodyweight_kg` and `wearable_score`; historical rows may carry the legacy `nutrition`, `hydration`, `fat_pct` or `grip_strength_kg` values, which the code rejects for new writes |
| value | numeric; the registry metric's scale for core fields (1–5 by default), positive for device fields, 0–100 for wearable_score |
| source | `manual` or `import` (import rows stay in `readiness_day`) |
| recorded_at | when it was entered |
| note | optional |

The closed `field` CHECK was removed by migration 0082 so a registry-added metric needed no
schema change; validation lived in the retired registry layer. Manual readings were one row per
field, never an update: the latest entry won **per field** over the imported `readiness_day` row,
and the imported fields around it survived (`DEC-READINESS-03`). The retired query returned
`sources` and `manual_merge_note` (imported value, manual value, winner) so the override was
auditable. **No reader or writer remains** — `queries.readiness_day` was deleted — so the table
is history only.


### 5.1a `healthkit_readiness` (append-only, Phase 3A)

| column | notes |
|---|---|
| observation_id PK | opaque uuid4 hex |
| device_id | FK to `ios_device`; observations are device-scoped |
| on_date | server-local date the observation is used for |
| field | `hrv_ms`, `rhr_bpm` or `bodyweight_kg` |
| value | positive finite observation |
| sample_id | HealthKit object UUID |
| sample_at | canonical UTC ISO-8601 sample timestamp |
| source_name, source_bundle_id | provenance only; not used for source classification |
| source_class | `apple_watch`, `non_apple_watch` or `unknown` |
| source_model, source_manufacturer | optional HealthKit device metadata |
| imported_at | UTC ISO-8601 import time |

Migration 0055 rebuilt the table to add `bodyweight_kg` to the field check while preserving rows.
One immutable identity is device + field + sample_id. Identical complete observations are no-ops;
any changed value, timestamp or provenance attribute is a conflict.

**History only.** The table is no longer read or written by the readiness path: the iOS HealthKit
route still accepts `bodyweight_kg` samples, but it writes them to the `measurement` log, not
here. Historically it was the middle precedence layer (manual `readiness_entry` >
`healthkit_readiness` > imported `readiness_day`), applied by a canonical readiness query that
was deleted with the retirement. No raw HealthKit time series is stored.

### 5.2 `readiness_override` (append-only)

| column | notes |
|---|---|
| override_id PK | opaque id |
| effective_on | the day the override applies to |
| scope | `global` only since migration 0089 |
| value | 0.00–1.00, same scale as the computed score |
| reason | required |
| source | user |
| created_at | when entered |

Historically the latest row for a date replaced the computed score and its value went through the
load-factor table without bypassing a constraint or injury ceiling. Migration 0089 narrowed
`scope` to `global` and deleted the non-global rows (none existed), so there was no per-pattern
override. **Nothing reads this table now** (`DEC-READINESS-25`). The legacy
`squat_readiness`/`bench_readiness`/`deadlift_adjustment` columns are calibration labels, not
manual inputs.

The retired derivation — sentinels, merge, storage and what moved a load — is
[`docs/READINESS.md`](../../archive/readiness/READINESS.md). The overlay no longer replaces anything: no score is
computed and nothing reads this table. `config/readiness.v1.yaml` and `MOD-FAT-001` were removed
with `DEC-READINESS-25`.

### 5.3 `readiness_registry` (append-only, date-effective)

| column | notes |
|---|---|
| registry_id PK | opaque id |
| effective_from | date the version takes effect |
| schema_version | payload schema (currently 1) |
| payload_json | metrics, weights, baselines, minimum-field rule and wearable blend |
| note | optional, why the version exists |
| created_at | when appended |

Historically the latest row with `effective_from <= date` won. The seed (version 1, 1970-01-01)
reproduced the pre-registry score; every edit appended a version effective the same day and
history was never updated. The payload was validated in code: keys had to exist in
`metric_definition`, role bounds were core 0.05–2.0 and device 0.05–1.0, a device metric needed
its own baseline/readings/slope, and `require_any_of` had to name enabled core metrics.
**No version is written or read now** (`DEC-READINESS-25`); the registry is history. See
[`READINESS-SCORE.md`](../../archive/readiness/READINESS-SCORE.md) section 2.1b1.

### 5.3a `readiness_setting` (historical, no longer written)

The former per-athlete overlay is retained for history only; nothing reads or writes it after
2026-11-25 (`DEC-READINESS-21`). Its columns were `setting_id`, `effective_from`,
`baseline_days`, `baseline_min_readings`, `hrv_slope`, `rhr_slope`, `hrv_weight`, `rhr_weight`,
`wearable_weight`, `note`, `source` and `created_at`.

## 6. `vbt_calibration` — append-only, versioned

| column | notes |
|---|---|
| calibration_id PK | |
| exercise_id / vbt_family | which target this calibrates |
| scope | `lift` \| `family` \| `global_prior` |
| rep_count | target applies at this rep count |
| rir_low / rir_high | the window bounds, e.g. 2 and 3 (stored as two columns so SQL can compare) |
| velocity_median, velocity_mad | m/s; the median fallback |
| velocity_low, velocity_high | robust band with relative floor |
| velocity_slope, velocity_intercept, velocity_rir_coef | fitted line of mean velocity on load and RIR; null on a median-only row |
| velocity_residual_mad, load_min, load_max | fitted spread and the range a load-conditioned target may use |
| velocity_rep_coef, reps_min, reps_max | pooled rep-count fallback: the rep term and the observed rep range (migration 0084) |
| fit_method | `line`, `pooled` or `median` (null on pre-0083 rows) |
| n_sets, n_sessions, window_start, window_end | provenance |
| method_version | calibration algorithm version |
| params_json | k, floor, exclusions — hashed |
| source | `computed` \| `override` |
| override_reason | required when `source = override` |
| valid_from, valid_until | overrides may expire |
| supersedes_id | |

A prescription stores the `calibration_id` it used, so a past call is reproducible even
after recalibration.

## 7. `rule_document` / `rule`

| column | notes |
|---|---|
| document_id PK-part | `programme.constitution`; the key is (document_id, version), because a new version is a new row |
| version | semver |
| effective_from | date |
| source_hash | hash of the YAML |
| body_yaml | the full document |

`rule` holds one row per rule ID (`PRG-RIR-001` …) with `severity`, `scope`, `check_fn`,
`citations`, and `depends_on_data_decisions`. Rules are immutable; a change is a new
document version.

## 8. `prescription` / `prescription_item` — append-only

| prescription column | notes |
|---|---|
| prescription_id PK | |
| run_id | trace |
| for_date | |
| session_type | squat/hinge/bench_squat/bench_hinge |
| fallback_level | `full` \| `fatigue_reduced` \| `llm_downgraded` |
| rule_document_version | |
| calibration_ids | JSON |
| approved_by | `deterministic` \| `llm+policy` |
| template_digest | nullable SHA-256 of the blueprint file used (migration 0048) |
| policy_digest | nullable SHA-256 of the resolver policy file; null on the fixed path |
| input_hash | nullable canonical resolver input hash; null on the fixed path |
| generated_session_json | nullable generated exercise/slot/top-set snapshot; Step 6 adds validated `slots` (chosen exercise, original sets/reps/RIR/rest, essential/power flags, load source, quality stop) for critique/exemption reads; null on the fixed path and pre-Step-6 snapshots remain readable |

| item column | notes |
|---|---|
| item_id PK | |
| prescription_id FK | |
| order_index | stable plan-item identity within a prescription/workout; live R8 edits preserve it (move changes only the list position) and add assigns the next value |
| exercise_id | |
| sets, reps_low, reps_high | |
| load_kg, load_basis, rounding_increment | |
| rir_target | |
| velocity_target | nullable, with `vbt_basis` |
| rest_s | |
| time_cap_s | legacy column retained for append-only history; no longer written or read by the engine |
| essential | 0/1 |
| rationale_refs | JSON list of rule IDs + data-point ids |
| e1rm_source_sets | nullable; usable sets behind a formula e1RM (NULL for overrides/fallbacks) |
| substitution_for | nullable |
| set_groups_json | ordered planned groups — `group_index`, sets, load, reps range and RIR; empty for straight sets. No role and no back-off ratio is stored; a legacy row that carries a role is read by list order (migration 0049, `DEC-RESOLVER-18`) |

### 8.4 `workout_form_rating` / `session_form_rating`

Optional post-lift form assessment, one 1-5 rating per exercise.

| table | purpose |
|---|---|
| `workout_form_rating` | append-only ratings while a workout is open; latest row per exercise wins |
| `session_form_rating` | materialised at workout end; later History edits insert a superseding row |

Rating 1-5, higher is better. The rubric scores the mean over rated lifts; an unrated lift is
not a zero. The imported `Form` column remains separate and unused because its direction is
unconfirmed.

## 9. `critique` / `rubric_score`

**Historical since 2026-11-13 (`DEC-EVAL-09`).** Nothing writes these tables any more: ending a
workout or editing history does not score a session. Existing rows stay append-only and are read
only by `GET /api/review/<session>` and History's mark count; `workout_session.critique_id` keeps
the last historical link.

`critique` stores the narrative plus `facts_hash`; `rubric_score` stores one row per
rubric item (`RIR_ADHERENCE` …) with `score`, `weight`, `evidence_refs`, `rule_ids`, and
`measurable` (0/1). Metrics that the data cannot support — imported-session duration, within-set velocity loss —
are stored with `measurable = 0` rather than a guessed score. Measured live-workout duration
is scored.

## 10. `run` — the trace

| column | notes |
|---|---|
| run_id PK | |
| started_at, finished_at | |
| input_hash | hash of the source rows used |
| code_version, config_hash | |
| window_start, window_end | |
| llm_model, llm_tokens | null when `NullLLM` |
| status | `ok` \| `llm_failed` \| `llm_downgraded` \| `error` |

`run_event` is the append-only log: ordered `(run_id, seq, kind, payload)` where `kind` is
`input` \| `feature` \| `tool_call` \| `llm_output` \| `policy_verdict` \| `artifact`.

---

## 11. Athlete state — constraints, suitability, metric definitions, symptoms

These tables exist so that constraints, injuries, tightness, suitability and preferences are
**state**, not prompt text. A hard constraint stored here can veto a prescription
deterministically, no matter what the LLM says. They are empty until the user answers
`private/docs/INFO-REQUESTS.md`.

### 11.1 `athlete_profile` — singleton, versioned

The former goal fields (`primary_goal`, `goal_rank`, `focus_lifts`) were removed in
migration 0044: no rule, feature, prescription or rubric read them, so keeping them implied
a behaviour the system did not have (`DEC-STATE-02`).

| column | notes |
|---|---|
| profile_id PK | |
| effective_from | state changes; a new row amends the previous state and old prescriptions must still explain themselves. The row's end is the next row's `effective_from`, so no `effective_to` is stored |
| competition_date | nullable |
| sessions_per_week_target | the *intended* frequency used by attendance/outcomes and the volume-budget projection; it does not schedule the programme |
| max_session_minutes | required positive planning ceiling for every time-dependent build; may be raised or lowered by the athlete. The column stays nullable for legacy rows, but a missing/NULL value at build time fails with a field error (DEC-TIME-01) |
| block_start_date | week 1 of the **erector ramp**, as the athlete declared it; it does not bound the programme (DEC-PROGRAMME-01). Resetting means a new profile row, never an edit (DEC-RAMP-01/02) |
| volume_budget_enabled | master switch for the weekly volume budget; 0 default. With it off the main-lift policy is ignored. With it on, the budget trims/tops up accessories and the main-lift policy controls main-lift treatment (DEC-VOLUME-06/08) |
| main_lift_policy | `preserve` (default) leaves main lifts at template sets; `reduce` caps the session to the effective weekly budget that is left, floors a main lift/primary compound at `main_lift_floor` and an accessory at the accessory floor; `drop` caps the same way with no floor and relabels the session as `volume_fill_<original>`/`technique` (9c) |

### 11.1a `settings_profile` / `prescription_profile` — step 4

| table | contents |
|---|---|
| `settings_profile` | append-only profile versions: `profile_id`, `effective_from`, `overrides_json` (complete map), `reason` (guarded changes), `created_at`; the latest effective row wins |
| `prescription_profile` | one resolved snapshot per prescription: `prescription_id`, `profile_id`, `settings_json` (registry + budget), `config_hash`, `created_at` |

Profile precedence is profile override > committed config (feature YAML, or
`config/settings-defaults.v1.yaml` for profile-backed defaults). Guarded-safety keys are rejected
until the step-5 confirmation flow. The snapshot freezes what a prescription actually used;
existing prescriptions without a row are not rewritten.

Historical profiles may contain the retired resolver weights
`resolver.weights.rotation` and `resolver.weights.preference`, or the four retired rotation
keys `resolver.rotation.main`, `resolver.rotation.accessory`, `resolver.rotation.default`
and `resolver.rotation.max_dwell`. Reading ignores exactly those keys and leaves the historical
row untouched; saving an unrelated setting strips inherited retired keys before appending the
new complete map. They are not active registry keys, defaults, snapshot values or UI controls,
and an explicit new write of any of them is rejected. The dwell model that replaced the rotation
keys is documented in [DWELL-AND-ROTATION.md](../methodology/DWELL-AND-ROTATION.md).

### 11.2 `athlete_constraint` — injuries, contraindications, mobility limits

Stored as `athlete_constraint`: `constraint` is a reserved SQL keyword (`DEC-STATE-01`).

| column | notes |
|---|---|
| constraint_id PK | |
| kind | `injury` \| `contraindication` \| `mobility` \| `asymmetry` |
| region | `low_back` \| `mid_back` \| `shoulder` \| `knee` \| `hip` \| `ankle` \| … |
| severity | `hard_exclude` \| `caution` \| `monitor` |
| forbidden_patterns | JSON, e.g. `["loaded_spinal_flexion"]` |
| forbidden_exercises | JSON list of exercise ids |
| rom_limit | nullable, e.g. depth constraint. **Captured only**: stored so the athlete's words are not lost, not read by any rule |
| since / settled_on | `YYYY-MM-DD` or `YYYY-MM`; a row applies to a day when `since <= day` and (`settled_on IS NULL OR settled_on > day`). Unstated onset means "always in force" |
| evidence | free text from the user, kept verbatim |
| source | `user` \| `clinician` |
| supersedes_constraint_id | the row this one replaces; NULL for an original (migration 0088) |
| retired | 1 marks a tombstone: this row supersedes a parent and contributes no rule |

`severity: hard_exclude` is evaluated by the policy engine with **veto** severity and is
never overridable by an agent. `caution` and `monitor` are **stored only**: they are recorded
for the athlete and no rule, ceiling or deload reads them, so they must not be presented as if
they changed a prescription.

#### Supersession and retirement (`DEC-STATE-04`)

The table stays append-only; a rule that changed or an injury that resolved is a **new row**.

- A replacement is a new row naming `supersedes_constraint_id`. A retirement is a tombstone:
  `retired = 1` plus the same pointer, because a resolved injury has no successor to name.
- A row is *current on a day* when that day falls inside its declared interval and its
  successor had not yet taken effect. Every pre-0088 row is an unsuperseded leaf, so nothing
  changed meaning on migration.
- The chain is linear by construction: a partial unique index on `supersedes_constraint_id`
  refuses a second successor, and the repository refuses to supersede a retired row.
- Read-time resolution uses the athlete's dates (`since`, `settled_on`). A row applies from its
  `since` and stops at the earlier of its `settled_on` and the day its successor takes effect.
  A replacement takes effect on its own `since`; when it declares none it is read as always in
  force, which ends its predecessor everywhere. A constraint recorded today that says
  `since: 2026-11-28` therefore leaves an earlier date alone, and one with no `since` is read as
  always in force, because an unstated onset is missing information rather than permission.
- A retirement is an act, not a condition: its tombstone copies the parent's declared dates, so
  the day the tombstone was recorded is the day the rule ends. That is the one place where the
  write date is the answer, and it is used only to bound the predecessor, never to state an
  onset.
- A historical evaluation therefore sees the rule that governed that day: a hard exclusion
  replaced in June still vetoes a May prescription, and a retirement today leaves every earlier
  day alone.

### 11.3 `exercise_suitability` — living per-exercise rating

| column | notes |
|---|---|
| exercise_id PK-part | |
| rated_on | last time the user revised it |
| can_do | 0/1 — physically possible |
| will_do | 0/1 — preference; the system may propose around a 0 but must not silently drop it |
| feels_bad | 0/1 — subjective, distinct from contraindicated |
| note | free text |
| source | `user` \| `observed` |

Deliberate distinction: `feels_bad` is a preference the prescription may work around;
`constraint.severity = hard_exclude` is a safety rule that vetoes. Conflating them would let
a preference masquerade as a medical restriction, or the reverse.

Stored rows always carry all three columns. At the API and state-import boundary, an absent
field **inside an existing rating** is normalized to `can_do = 1`, `will_do = 1` (won't-do
false) and `feels_bad = 0`. An absent rating is not a rating and does not receive those
defaults: it still follows the resolver's unrated mode (`DEC-RESOLVER-34`).

`rated_on` is a `YYYY-MM-DD` day and part of the primary key, so the table keeps at most one
rating per exercise per day. The web write path makes an identical repeated write a no-op;
a *different* rating for a day that already has one is refused with a field error and must be
recorded on a later date, because the append-only table cannot replace the earlier row.

A retrospective reader (`queries.exercise_suitability(as_of=...)`) takes the latest rating on or
before its date. Exercise selection and constraint evaluation pass their evaluation date, so a
rating recorded later cannot veto or permit an earlier selection. The profile is versioned the
same way by `effective_from`, and a `RuleContext` built for a date reads the profile version in
force on it.

### 11.3a `exercise_dwell_state` — mutable resolver cycle counter

The resolver's dwell model keeps one counter per exercise: how many completed training days
with at least one working set of that exercise the athlete has logged since the cycle started
(DEC-RESOLVER-15).

| column | notes |
|---|---|
| exercise_id PK | |
| done_count | completed exposures in the current cycle; wraps to 0 at `resolver.dwell.target` |
| updated_at | last write, the audit marker |

This table is **deliberately mutable**, unlike the append-only prescription and workout
tables. It is a cycle state, not a record: the counter is advanced by workout completion and
by the settings reconcile pass, and can be corrected from the Settings -> Resolver dwell
counters panel. The resolver only reads it. Migration 0072 creates it empty, so every exercise starts at 0. Full model, formulas
and rollback are in [DWELL-AND-ROTATION.md](../methodology/DWELL-AND-ROTATION.md).

### 11.3b `exercise_note` — athlete setup note per exercise

One current setup reminder per exercise (for example a rack pin, seat height or attachment). The
note is shown on the iPhone exercise screen during workouts and edited from the web exercise
dialog; it is athlete content, not taxonomy and not a training input.

| column | notes |
|---|---|
| exercise_id PK | canonical taxonomy id (not a foreign key: exercises live in YAML) |
| note | trimmed non-empty text, at most 2,000 characters; clearing deletes the row |
| updated_at | last write, ISO UTC with milliseconds |
| updated_by_device_id | nullable; the paired device that wrote an iOS update |

Migration `0098_exercise_note.sql` creates the table. Unlike the append-only training tables it
holds one mutable settings value; last successful write wins. The reference-bundle revision
includes a digest of this table, and each exercise's entry fingerprint includes its own note,
so a note edit refreshes only that exercise's cached library entry. Notes never enter the
training-configuration digest or a prescription.

### 11.4 `metric_definition` — declared measurement direction

`metric_definition` stores the metadata needed to interpret a periodic measurement:

| column | notes |
|---|---|
| metric_key PK | e.g. `vo2max`, `grip_strength_right_kg` |
| label | human name |
| scale_min / scale_max | bounds |
| higher_is_better | **0/1 — mandatory.** The documented trap (stress 5 = good) is exactly this field |
| aggregation | `mean` \| `max` \| `best_of_3` \| `last` |
| unit | `ms`, `bpm`, `kg`, `score`, `1-5` |
| source | device / app |
| active_from | |

It is consumed by the periodic **measurement** path (`features/measurements.py`,
`DEC-MEASURE-01`): a measurement whose key has no row, or whose direction changes, is
refused rather than reinterpreted.

`bodyweight_kg` is the one metric that is also a load-basis input: a bodyweight movement's
total mass needs the latest value at or before the session date, read from the measurement log
by the load solver (`workout.start` no longer carries a readiness snapshot). Its
`higher_is_better` flag is display-only; bodyweight never changes a prescribed load or RIR.

A metric that is split after rows exist (grip into hands, `DEC-GRIP-02`) keeps those rows
under their old key, because `measurement` is append-only. `legacy_aliases` in
`config/measurements.v1.yaml` names the metric that now owns them, and reads map the key
before filtering, so a request for the new key returns the historical rows. An alias may not
also be a configured metric, and its target must exist; the stored row keeps its original key.

`compare_with` is a catalogue-only display link: it puts two metrics on one web chart
(grip right/left) as independent series. It is not stored in `metric_definition`, never merges
the values, and the config refuses a self-link, a chain or a pair with different units.

**It never drove the readiness score.** The retired score read the `readiness_registry` in §5.3;
`metric_definition` supplies only the metric's label, scale and direction, and the table has no
weight/role, baseline or slope columns. Both the registry and the score are gone
(`DEC-READINESS-25`), so a new metric now needs only its definition row.

A future dynamic composite would need at least:

1. a declared weight/role per metric;
2. baseline and slope handling for device-derived fields;
3. a missing-data rule that distinguishes absent from zero;
4. a shadow mode before any load effect.

A row alone would still not be sufficient.

### 11.6 `e1rm_override` — a manual estimate that outranks the computed one

| column | notes |
|---|---|
| override_id PK | |
| exercise_id | canonical id |
| e1rm_kg | must be positive |
| effective_from / expires_on | an override may be temporary; NULL expiry means "until replaced" |
| reason | why it exists — a tested single, a post-layoff start |
| source | `user` \| `measured` \| `clinician` |
| created_at | set by the store |

Append-only: a correction is a new row, and the latest row whose window contains the
prescription date wins. A prescription cites the row as `e1rm_override:<id>`, so the number is
auditable even after the override is replaced.

### 11.6.1 `e1rm_override_withdrawal` — the append-only tombstone

| column | notes |
|---|---|
| withdrawal_id PK | |
| exercise_id | canonical id |
| effective_from | from this date the override no longer applies |
| reason | required; why the override was withdrawn |
| source | `user` \| `clinician` |
| created_at | set by the store |

A withdrawal is a dated record, not a delete. The latest applicable override and withdrawal
are compared by `(effective_from, created_at)`; a withdrawal wins an exact tie. Dates before
the withdrawal keep the override the prescription was built with, the engine falls back to the
formula from the withdrawal date, and a later override re-enables the manual basis. The
override row remains in place, so every `e1rm_override:<id>` citation stays valid. The State
view shows both kinds in one append-only ledger; the CLI exposes `e1rm withdraw`.

### 11.5 `symptom_log` — the manual input the constitution needs

| column | notes |
|---|---|
| logged_on | |
| timing | `pre_session` \| `post_session` \| `next_morning` |
| region | one of the 11 configured regions (`low_back`, `biceps`, `knee`, `shoulder`, …); the list lives in `config/injuries.v1.yaml`, not in the schema |
| level | 0–3 agreed scale (see INFO-REQUESTS §6); unchanged |
| side | nullable; `left` \| `right` \| `bilateral` \| `central`. Validated at the write boundary against `config/symptoms.v1.yaml` |
| note | |
| attributed_session_id | nullable; one completed `session` row; validated in code, not a foreign key |
| attributed_exercise_id | nullable; at most one lift actually performed in that session |
| onset_on | nullable; required when attributed, `<= logged_on` |
| attribution_confidence | nullable; `possible` \| `likely` \| `strong` |

v0.1 recorded **one pre-session number for the whole back** (`DEC-SYMPTOM-01`). Since
2026-10-19 the same 0-3 scale is recorded **per region** (`DEC-SYMPTOM-03`): eleven training
groupings are configured, and the scale itself never changed. The region is load-bearing, not
decorative. Every back rule
reads `low_back` only, so a knee reading cannot trigger `MOD-BACK-001` or reset the back
signal. Multiple entries per day are allowed and the latest wins (migration 0005), so a
correction is an insert. A reading is a **flare** at any positive level: level 1 is mild
(effort-only) and level 2-3 is full (`DEC-SYMPTOM-07`); a later level-0 reading is the only
settlement (`DEC-SYMPTOM-08`). No reading is `unknown`, never "no flare".

Migration `0093` (2026-12-08) dropped the retired `settled_within_48h` column; historical
rows keep their level and note, and nothing reads a settlement answer any more.

Migration 0047 adds the four nullable attribution columns. They are optional and display-only
apart from one consumer: the local reactive deload may narrow its scope to the attributed lift
(`DEC-PROGRAMME-15`). The shared validator enforces the cross-field rules (a session implies
onset and confidence; the lift must have been performed in that session; the session is within
the 7-day `attribution_lookback_days`; a `pre_session` reading cannot point at a session on its
onset date). Historical rows stay `NULL` and are never rewritten. Attribution never feeds the
injury signal, suitability, selection or load; the deload scope is the only prescription path
that reads it. See [`INJURY-ATTRIBUTION-PLAN.md`](../../plans/INJURY-ATTRIBUTION-PLAN.md).

### 11.6 `symptom_character` — description attached to one reading

Migration `0086` adds `symptom_log.side` and a child table:

| column | notes |
|---|---|
| log_id | references `symptom_log(log_id)`; no orphan labels |
| character_id | one of the ids in `config/symptoms.v1.yaml` (`pain`, `stiffness`, `mechanical`, …) |
| created_at | when the label was appended |

Primary key `(log_id, character_id)`: one label appears once per reading, and any number of
labels can attach to it. No-update and no-delete triggers make the child rows append-only like
their parent, so a correction is a new reading, not an edit.

Nothing reads a character. It does not enter the flare definition, the injury signal, exercise
selection or a prescription (`DEC-SYMPTOM-05`). Severity remains the 0-3 scale, so no
historical value needed converting and no scale marker was introduced.

### 11.7 Region policy

Each region carries `policy: {signal, deload}` in `config/injuries.v1.yaml`, and all eleven
ship with both on. The flags exist so one consumer can be removed for one region without a code
change (`DEC-SYMPTOM-06`): `signal: false` keeps the logs and the deload but removes the flare
ceiling, selection penalty and review certificate; `deload: false` keeps the signal but never
eases a prescription. The flags are read where the signal is built
(`features/injury_signal.py`), not at the storage layer: every configured region stays
selectable in the CLI and the web form.

The per-region signal built from this table is documented in
[`INJURY-SIGNAL.md`](../readiness/INJURY-SIGNAL.md); how to log an episode, and what to record when it
settles, is in [`SYMPTOM-LOGGING.md`](../readiness/SYMPTOM-LOGGING.md). Which exercises load a region is
config, not schema.

Until this table has rows, MOD-BACK-001 and the PRG-EREC-001 stability gate return
`unknown` — visibly, in the run report.

---

## 15. `exercise_remap_log` — one-off variant identity rewrite

Migration `0014` canonicalised synthetic `pattern:*` identities in `clean_set` to named
variant entities. `clean_set` is normally append-only; the migration temporarily drops its
update trigger, records every change here, then recreates the trigger. Raw rows are untouched.

`0015` split Close Grip Pulldown from `lat_pulldown`, and `0060` split Side Plank and Chinese
Plank from the generic `plank` (`DEC-VARIANT-04`). Each records every rewritten row here.

| column | notes |
|---|---|
| raw_id | source raw row |
| old_exercise_id | previous synthetic or canonical id |
| new_exercise_id | canonical variant id |
| reason | migration reason |
| created_at | |

Exceptions: `Competition Deadlift` keeps date-scoped sumo/trap-bar resolution; `Hyperextensions`
keeps its own id and remains `history_equivalent_of: back_extension`. Migration `0015` later
split `close_grip_pulldown` from `lat_pulldown` using the same audit table.

---

## 16. `workout_session`, `workout_set`, `workout_event` — live workout mode

Migration `0017_workout` adds the live workout lifecycle. A workout is operational state: the
prescription and the sets are immutable, while the workout status and end fields are updated
until completion.

`workout_session`:

| column | notes |
|---|---|
| workout_id | UUID |
| prescription_id | nullable link; the snapshot is `plan_json` because the displayed prescription is frozen at start |
| for_date / session_type | copied from the plan |
| status | `in_progress` \| `completed` \| `abandoned` |
| plan_json | frozen prescription payload; later regeneration cannot rewrite it. Items may carry an optional structured `vbt` target (target/band, rep count, RIR band, scope/family, sample size, method version, calibration id) |
| plan_modified_json | **legacy only** — the last in-workout edit of an old client; null for frozen plans and never written after start (`DEC-RESOLVER-23`) |
| readiness_json | **legacy**: always the empty object `{}` since the 2026-12-06 retirement; old rows keep the snapshot they were started with |
| started_at / ended_at | ISO timestamps |
| duration_measured_s / duration_min / duration_source | measured timer and optional manual override |
| session_rpe / session_rpe_recorded | required unless explicitly not recorded |
| notes | |
| critique_id | deterministic rubric persisted at End workout |
| reviewed_at | set when human review marks are saved |
| provenance | `issued_plan` \| `manual_recovery` (migration `0097`, default `issued_plan`) |
| recovered_from_issued_plan_id | the refused plan a manual recovery came from; no FK, because the `plan_not_found` case has no plan row |
| recovered_execution_id | the refused execution's identity; unique partial index, so one execution recovers at most once |
| recovery_payload_hash | canonical hash of the recovery request; a duplicate with different content is an explicit conflict |

**Manual recovery (migration `0097`, strength-app#6).** A session performed after its
issued plan was refused at start (expired, superseded/invalidated, consumed by another
workout, not executable, not bindable, or the plan row gone) is recovered as a completed
`workout_session` with `provenance = 'manual_recovery'`, a fresh `workout_id` (never the
refused `execution_id`), `plan_json = {"items": []}`, `prescription_id` NULL,
`session_type`/`for_date` from the plan row else the client's captured values (including
`unknown`, which has no rotation family), the committing phone as `owner_device_id`, and
the bodyweight-only readiness snapshot an ordinary start records. The original
`ios_issued_plan` row is never mutated — not consumed, `workout_id` not set,
`execution_id` not bound — and pairing resolution for the recovered workout follows
`recovered_from_issued_plan_id` when that row exists. Stored sets carry no plan
attribution; the captured attributions, refusal, server-recomputed reasons, preserved
pairing, origin devices, source operation ids and audit-only execution changes live in
the append-only `manual_recovery` `workout_event`. The materialised `session` row carries
`source = 'manual_recovery'` and a `manual_recovery` flag. Policy: the training counts in
history, volume, fatigue, progression/e1RM, rotation, dwell and derived analytics, but
makes no adherence claim — adherence is unavailable with reason `manual_recovery`, and
recovered sessions are excluded from adherence analytics, observations comparable
sessions and the role-quality previous-plan reads (`queries.last_completed_workout` /
`completed_workout_plans`), whose empty snapshot is not a previous prescription.

`workout_set` is append-only. A removed set is an event, not a DELETE. Migration `0049` also
adds `clean_set.set_role`, copied on materialisation; it is nullable so imported and historical
straight sets need no backfill.

**2026-11-20 amendment — frozen plan and performed-set attribution.** The [resolver
prescription structure
plan](https://github.com/georgesdib/strength-app/blob/main/docs/plans/RESOLVER-PRESCRIPTION-STRUCTURE.md)
is implemented by migration `0073`: a nullable `substitutes_plan_item_index` on `workout_set`
and `clean_set`, copied on materialisation. Resolver specificity reads previous exposure from the
performed working-set rows and this attribution, never from the frozen plan, so a substitution
counts as the exercise actually trained. New sets no longer write `set_role`; legacy role
values stay read-only provenance and are not used for matching or decisions (plan D11/D18,
`DEC-RESOLVER-23`). A substitution set carries the same slot in `prescription_item_index` and
`substitutes_plan_item_index`; an addition is extra work with no plan attribution. A stale
`plan_item_index` that names another exercise is dropped rather than rejected.

| column | notes |
|---|---|
| set_id | autoincrement |
| workout_id | parent |
| exercise_id / set_index | one set per exercise per index |
| load_kg / reps / rir / velocity | actual values |
| source | `manual` \| `import` \| `device` |
| prescription_item_index | stable plan-item identity (`prescription_item.order_index`), when matched; not the current display position. Legacy rows may hold a position, resolved only by an exact identity or a same-exercise fallback |
| set_role | **legacy only** — nullable `top_set` / `back_off`; new rows stay null and the value is never an input (migration 0049) |
| substitutes_plan_item_index | nullable; the frozen plan slot a performed set replaced, also stored in `prescription_item_index`; null for ordinary and extra work (migration 0073) |

`workout_event` records `start`, `add_set`, `update_set`, `remove_set`, `restore_set`, `end`,
`abandon`, `reviewed`, `import_applied`, `import_undone` and `manual_recovery` (the
recovery audit event above) with an optional `target_set_id`;
it is append-only. Actual-set corrections and imports replay these events rather than mutating
`workout_set`. A retried set is recognised only by the complete immutable payload, and both the
automatic `set_index` allocation and the attribution check run inside the same write transaction
as the insert.

Late reconciliation adds four event types to the same stream: `late_reconciliation` (opens the
window with `pending_devices` and `closes_at`), `late_set` (a set applied after completion),
`reconciliation_closed` and `late_rejected` (an arrival after the window, preserved with its
payload and excluded from totals). The window length is `ios.v1.yaml: reconciliation_window_days`
(default 7), and its deadline runs from when the window opens on the server, not from the
workout's `ended_at`; a late finish replay can therefore still open a live window. A late set
is written into `clean_set` and the `session` totals are recomputed, so
reports and analytics see it; plan-completeness flags are deliberately left unchanged.

Execution changes add `substitution` and `addition` rows to the same append-only stream. Their
`payload_json` carries `client_event_id`, the slot (`plan_item_index` or `after_item_index`),
the exercise, the reps/RIR shape, the solved prefill and its reason. A unique index on
`(workout_id, json_extract(payload_json, '$.client_event_id'))` makes the client identity the
idempotency key, and the row identity is the execution watermark returned by
`GET .../execution` (migration `0073`, `DEC-RESOLVER-23`).

Optional per-rep velocity detail has its own append-only tables:

- `workout_rep_event` — per-set snapshot while the workout is in progress (`reps_json`, source,
batch); a correction is a new event, not an update;
- `clean_rep` — one row per rep after materialisation, linked to `clean_set.set_id`; the set mean
remains `clean_set.velocity_mps`.

On completion, `workout.py` materialises the workout into the normal pipeline once:

- a `session` row with `session_id = workout_id`, `source = 'workout'`
  (`'manual_recovery'` for a recovered session, with a `manual_recovery` flag),
  `prescription_id`, `workout_id`, measured duration and sRPE;
- one `raw_row` + `clean_set` row per actual set, preserving `prescription_item_index` and
  `substitutes_plan_item_index`;
- optional `session_feedback`.

This keeps e1RM, volume and review on one actual-session source of truth. In-workout CSV
import writes `workout_set` rows (or append-only `update_set` events when replacing a set);
RPE is converted to RIR at import, with RIR 6 marking a warm-up. A second optional per-rep CSV
can attach rep velocities by exercise + set; it never creates a set. Date-less backfill is not
supported.

## 16a. `workout_execution_event` — append-only execution telemetry

Migration `0057_workout_execution_event` adds a separate event stream for when work actually
started and ended. It is observational only: it never creates or changes `workout_set`, never
changes the prescription, and never feeds e1RM, volume, readiness or progression.

| column | notes |
|---|---|
| event_id | client-generated UUID primary key; the idempotency identity |
| workout_id | FK to `workout_session`; ownership is additionally checked through `ios_issued_plan.device_id` |
| event_type | validated enum: set/rest/exercise start+completion, rest skip/extension, workout pause/resume |
| plan_item_index | stable plan-item identity, nullable and not a display position |
| set_id | nullable FK to `workout_set`; must belong to the workout |
| local_set_id | nullable client set identity when no server set ID exists yet |
| occurred_at | original device ISO-8601 timestamp with timezone |
| received_at | server receipt timestamp |
| device_id | authenticated device; source is currently `ios` |
| payload_json | event-specific validated object (for example `prescribed_rest_s`, `added_s`, `actual_rest_s`, `exercise_id`) |

Triggers reject `UPDATE` and `DELETE`. Indexes cover workout/time, workout/type/time,
workout/set_id and workout/local_set_id. A batch is all-or-nothing and is capped at 100 events.
Late replay is allowed only when `occurred_at` falls within the workout's start/end bounds;
original occurrence time is never replaced by receipt time.

## 16b. `observation` — append-only AFC-3 output

One row per rendered longitudinal observation, written by `features/observations.py` when the
read-only report is requested. `observation_id` is deterministic over family, window, gate `n`
and the AFC evidence id, so re-requesting the same evidence is a no-op (`ON CONFLICT DO
NOTHING`) and changed evidence appends a new row rather than rewriting the old one. The table is
append-only by trigger, holds `payload_json` for reproducibility, and is never read by the
training engine. Abstentions are not stored — a family that cannot support a claim has no row.

Derived execution analytics are computed on read from this stream plus `workout_session`; there
is no materialised analytics table. `set_started`/`set_completed` pairing produces a duration
only when both timestamps exist. Rest intervals require explicit `rest_started` and
`rest_completed` or `rest_skipped` events. Overlapping intervals are unioned before summing.
`workout_paused`/`workout_resumed` intervals are likewise unioned and subtracted from set, rest,
exercise and transition durations and from the timing split: `total_elapsed_s` stays wall-clock,
`paused_s`/`active_elapsed_s` are reported when a pause or resume event exists, and the timing
categories sum to `active_elapsed_s`. A repeated pause or unmatched resume is malformed sequence
(counted in data quality, ignored for arithmetic); an unclosed pause extends to the workout end
and is flagged. Workouts with no pause/resume events produce the unchanged legacy payload.
Historical workouts with no events report missing coverage rather than fabricated metrics.

---

## 17. Deleting or voiding a session

**There is no hard-delete path.** `clean_set`, prescriptions, critiques, rubric marks,
calibrations and AFC observations are append-only; deleting a session would retroactively change
e1RM, volume,
review and future prescriptions. The store's delete triggers enforce this for `clean_set`.

What exists:

| Situation | Action |
|---|---|
| Workout still `in_progress` | **Abandon** it; it is not materialised as a completed session |
| Wrong set during an active workout | **Remove** it, or edit load/reps/RIR/velocity |
| Completed workout | Correct it in **History**; append-only supersession, no delete or overwrite |
| Imported session | Correct it in **History**; no delete action |

**Recommended future operation: void, not delete.** A completed session should keep its rows and
gain an append-only `session_void` event with a reason; analytics/review/volume/e1RM would filter
it out, and an unvoid event would restore it. This is **not implemented** and is not scheduled.
Do not disable the append-only triggers to “clean up” history.


### 17.1 Corrections for completed sessions

Migration `0030_session_history` adds `clean_set.voided`, `session.needs_review`,
`session.edited_at` and the append-only `session_edit` audit table.

A correction does **not** update `clean_set`:

- an edited set inserts a new `clean_set` row with `supersedes_id = old.set_id`;
- a removed set inserts a tombstone (`voided = 1`) that supersedes the old row;
- readers use the leaf row: `voided = 0` and no child references it;
- `session` totals and `needs_review` are rebuilt;
- a new critique supersedes the old one;
- old human marks remain but are excluded from calibration while `needs_review = 1`;
- saving marks clears `needs_review`.

Date and session type are read-only in this first version. The correction stores before/after JSON
in `session_edit`, so the edit itself is auditable. Form values are validated before any write;
the set/form/feedback/audit writes run in one transaction, and the derived critique rebuild uses
its own savepoint so a rebuild failure cannot partially commit or roll back the correction.

Whole-session **void/unvoid** is separate: `session.voided` is the operational flag and
`session_void` is the append-only event log. A void keeps every row, excludes the session from
set/session reads and calibration, and can be reversed. It is not a delete.

`vbt_override` stores append-only set-mean and per-rep velocities. A NULL `rep_index` is the set
mean; a numbered row is that rep. Overrides can fill a missing value or supersede a device value;
they never mutate `clean_set` or `clean_rep`.

## 18. `declared_break` — holiday, deload and test weeks

| column | notes |
|---|---|
| break_id | |
| starts_on / ends_on | inclusive ISO dates; `ends_on >= starts_on` is a CHECK |
| reason | `holiday` | `deload` | `test` | `other` |
| note | free text |
| cancels_break_id | set on the row that **cancels** another break; NULL on a real break |
| recorded_at | |

Append-only (no-update and no-delete triggers, migration 0035). A break row is a real interval
unless another row names it in `cancels_break_id`; rows that only cancel are audit records, not
intervals. Reads: the trained-week index subtracts every week that contains a break day, so the
DUP cycle and the erector ramp freeze for that week (`DEC-CONTINUITY-04`, `docs/technical/readiness/CONTINUITY.md`).
Nothing else reads this table — no load, RIR or set depends on it.

### Scheduled-deload decisions (migration `0087_scheduled_deload_decisions.sql`)

`scheduled_deload_decision` is the backend's append-only, event-scoped decision log. The stable
event identity includes the effective schedule anchor and the seven-day window start; decisions
are therefore independent across scheduled blocks.

| column | notes |
|---|---|
| decision_id | append-only decision identity; latest row for an event is authoritative |
| event_id | stable scheduled event identity |
| schedule_anchor / window_starts_on / window_ends_on | event boundaries used when the choice was recorded |
| decision | `accepted`, `deferred` or `dismissed` |
| decided_at | decision timestamp |
| operation_id | unique request operation identity for idempotent writes |
| consumed_by_issuance_id | prescription issuance that consumed the decision; for defer, that issuance proceeds without the deload |
| reconsider_after_issuance_id | the issuance the deferral already answered; eligibility is "any other issuance", so this column is what decides re-presentation |

No-update/no-delete triggers preserve every decision. Re-presentation is decided by this table, not
by the clock: a deferral is presentable only to an issuance other than
`reconsider_after_issuance_id`, so the request that recorded it is not asked again and every later
request is. Because issuance forces an answer, an unresolved deferral means no later issuance
occurred, which is why `programme.header` reports it as `none` while it is in force rather than as
an actionable suggestion.

An unresolved deferral is also retired when the schedule produces a newer block: the window start
of the newest occurrence is the lower bound for a pending deferral, so an older block's deferral is
never presented again. Its row is kept and stays readable; only its eligibility ends. This holds
even when the intervening block was skipped without any prescription request, so a stale suggestion
cannot resurface two blocks later.

Acceptance applies the scheduled deload from the consuming prescription on, for the rest of that
scheduled deload week. Dismissal suppresses that event, and a later scheduled block has a new event
id. Reactive deloads remain automatic and do not wait for scheduled confirmation, but an accepted
scheduled decision outranks them for that issuance; deferred and dismissed decisions leave the
reactive one in place. `build_inputs_json` freezes the scheduled event and decision for the
asynchronous iOS worker; the worker does not re-read a changed scheduled decision.

Migration `0085_deload_schedule_postponement.sql` and its append-only
`scheduled_deload_postponement` rows store the fourth standing choice, restored 2026-12-09: a
postponement moves the deload week and re-anchors the cycle, and existing rows remain part of the
effective schedule anchor calculation.

## 19. `ios_device` / `ios_pairing_code` — iPhone credentials

Migration `0052_ios_device` adds the Phase 1 credential boundary. Both tables are additive and
nothing in training, readiness, prescription or review reads them; deleting both restores the
non-iOS server unchanged. Only SHA-256 hex digests are stored: the plaintext code is printed
once by the CLI and the plaintext token is returned once by the pairing exchange.

`ios_device`:

| column | notes |
|---|---|
| device_id | uuid4 hex, primary key |
| label | device label; default `iPhone`, trimmed to 1-40 characters |
| token_hash | hex SHA-256 of the bearer token; UNIQUE |
| created_at | UTC ISO-8601 |
| last_seen_at | UTC ISO-8601, nullable; updated at most once per 60 seconds |
| revoked_at | UTC ISO-8601, nullable; set by `strength-coach ios revoke` and never cleared |

`ios_pairing_code`:

| column | notes |
|---|---|
| code_hash | hex SHA-256 of the 8-digit code; primary key |
| created_at | UTC ISO-8601 |
| expires_at | UTC ISO-8601; default 300 seconds after creation |
| attempts | failed-exchange count, capped at 5 |
| used_at | UTC ISO-8601, nullable; single use |

The plaintext code/token never appear in a row, the application log or an error body.
`last_seen_at` is audit/diagnostic, not an authorization input. The accepted risk of an
8-digit digest is bounded by the TTL, the five-attempt limit, single use and the database being
local-only ([IOS-PHASE-1-CONTRACT.md](../../design/IOS-PHASE-1-CONTRACT.md) §4).

## 20. ios_issued_plan / ios_operation_receipt — Phase 2 workflow

Migration 0053_ios_workflow adds the Phase 2 plan/retry boundary. Both tables are additive;
no training, readiness, prescription or review calculation reads them, and dropping both restores
the non-iOS server unchanged apart from the already-created prescription/workout rows.

**R7 rebuild (migration `0056`, implemented 2026-11-08).** `ios_issued_plan` is now a
request-and-result row: it carries `status` (`queued`, `building`, `ready`, `error`, `skipped`),
`requested_session_type`, `settings_json`, `build_inputs_json`, two deadlines
(`request_expires_at`, `plan_expires_at`), error fields, and a nullable `prescription_id` because
the normal prescription is written in the start transaction rather than at issue. The table below
keeps the Phase 2 names for continuity; the current shape is
[`design/IOS-R7-CONTRACT.md`](../../design/IOS-R7-CONTRACT.md) §3, and §3.1 records the exact mapping
used for every existing Phase 2 row (nothing dropped, deadlines reused, consumed/superseded state
preserved).

ios_issued_plan:

| column | notes |
|---|---|
| issued_plan_id | uuid4 hex, primary key |
| device_id | references ios_device; device-scoped |
| prescription_id | references the normal prescription; NULL for a post-R7 preview until start |
| for_date | Europe/London YYYY-MM-DD the plan is for |
| session_type | resolved session type |
| plan_json | exact plan shown to the client; never supplied by the phone |
| readiness_json | **legacy**: always `{}`; readiness no longer gates or is stored at start |
| readiness_ack | *(removed by migration `0092`)*: the retired acknowledgement. The plan request now rejects it as an unknown field |
| created_at | UTC ISO-8601 |
| request_expires_at / plan_expires_at | build deadline (`plan_request_ttl_seconds`, default 15 min) and startable deadline: the later of `ready_at + 1h` and 22:00 Europe/London on `for_date`, stored UTC (strength-app#5; the fixed issued-plan TTL is retired) |
| consumed_at | set atomically with workout creation |
| superseded_at | set when a newer issue replaces this live plan, the pairing is revoked, or a settings/config/generator change invalidates it; the row is never deleted |
| workout_id | references workout_session after start |
| execution_id | uuid4; the workout the plan will become, minted at issue (migration 0076) so an offline start can name it before it reaches the server |
| load_catalogue_json | the resolver's own load output for every taxonomy exercise (migration 0077), shipped so an offline substitution applies a server decision; null on older rows |
| error_details_json | structured recovery facts for a failed build (per-session `reasons` and `suggestions`), written by the worker (migration 0090) and returned inside the plan-state `error`; null when the failure has none |
| validity_fingerprint | SHA-256 of the effective plan-affecting settings/config/generator inputs for `for_date` at issue (migration 0096); a later mismatch supersedes the live row without regenerating. NULL on pre-0096 rows, which are superseded on first comparison |
| plan_origin | `requested` (athlete asked) or `pregenerated` (daily 02:00 Europe/London ensure job, migration 0096) |

A partial unique index permits one live, unstarted plan per device, and a unique index on
`execution_id` permits one plan per execution. `for_date` may now be today or yesterday at start,
and the bind is judged by the client's recorded `started_at` against the plan's own window, so a
session started at 23:50 and synced at 00:10 keeps its real start and date. Issuing supersedes the old
live plan before inserting the new one. A consumed plan returns its in-progress workout on a
same-key replay; a completed/abandoned or superseded plan is a 410.

ios_operation_receipt:

| column | notes |
|---|---|
| device_id + operation_id | composite primary key; operation UUID normalized lowercase |
| route | exact request path |
| request_hash | SHA-256 of canonical JSON body |
| response_status / response_json | stored 2xx response |
| created_at / expires_at | UTC ISO-8601; 30-day retention |

Only successful 2xx responses are stored. The receipt lookup and mutation execute in one
BEGIN IMMEDIATE transaction; a concurrent duplicate waits, finds the committed receipt and
replays it. A receipt uniqueness race is rolled back and re-read rather than returned as 500.
A device cannot see another device's plan or receipt. The client keeps its operation UUID and body
only in memory; a lost response cannot be replayed after app termination until a durable
pending-mutation journal is added (ROADMAP §4.30 R1).

## 21. Cardio corpus — `external_workout`, `health_sample`, `workout_link`, `external_status_event`

Machine-observed activity from Apple Health and HealthKit. Deliberately separate from both
`session` (what was trained): a HealthKit
workout is an external source record, not a training session. The design decisions behind this
domain are recorded in the portfolio plan, `docs/plans/CARDIO-STAGE.md`; this section documents the
schema only.

| Table | Holds | Notes |
|---|---|---|
| `external_workout` | One imported workout: activity type, interval, summary statistics, provenance | Append-only. Identity is `external_key`, never device-scoped |
| `health_sample` | Heart-rate and power samples associated with a workout or its 10-minute recovery tail | Append-only. `association` and `external_workout_id` must agree |
| `workout_link` | Append-only link/unlink events between a workout and a session | Current state is the latest event per pair; `unlink` names what it retires |
| `external_status_event` | Absence, unavailability, confirmed deletion, reappearance | Deletion is an event, never a delete |
| `cardio_sync_state` | Ingestion checkpoints: `history_cutoff` and anchor state | The only mutable row set in this domain |

**Identity.** One column, two sources: the HealthKit object UUID for rows from the app, a `sha256`
content key for rows promoted from an export (which carries no sample UUIDs). The timeline is split
at `history_cutoff`, so the two regimes never need to reconcile. Keys are stored as the 32-byte
digest (BLOB), not as hex text: hex doubles the key in the row and again in every index over it,
which measured ~41 MB on the first real corpus for no benefit. Hex appears in logs and messages only.

`measurement.external_id` stays TEXT because it sits in an existing text-keyed table; the import
writes that one as hex.

**Units.** Seconds, metres, kilojoules, beats per minute. `timezone` retains `HKTimeZone` where
present so local-day attribution does not silently use the server's zone.

**Effort and hiding.** `external_workout.srpe` (migration `0067`) holds Apple's per-workout effort
score, 1–10, the same scale as session RPE and written by the watch app. `cardio_exclusion` (`0068`)
records hide/show as append-only events, latest wins; every read path and the linker filter on the
current state, so hiding removes a workout from metrics without deleting it.

**Manual entry is retired (2026-11-17).** `cardio_log` was dropped by migration `0069` after its
write paths — the web form, `POST /api/cardio`, the `cardio` CLI command and `append_cardio` — were
removed. This corpus is the only activity history, and a session recorded without a device is
absent rather than unclassified. Hiding (`cardio_exclusion`) is the correction path.

**Statistics, not duplicate sets.** The summary columns (average/max heart rate, active energy,
distance, `avg_mets`) are what the metrics read; the raw series lives in `health_sample`. Nothing
here creates, edits or voids a `session`.

**Measurement columns.** VO₂max is a periodic outcome, not daily state, so it belongs in
`measurement` beside body-fat and steps rather than in a cardio table.
`measurement.external_id` (with a partial unique index) makes a re-import idempotent, and
`measured_at` keeps the sample timestamp that `measured_on` cannot express.

## Related

- **UI surface:** [UI-MAP.md](../reference/UI-MAP.md)
- **Evidence:** [REFERENCES.md](../reference/REFERENCES.md)
- **Decisions:** [DECISIONS.md](../decisions/DECISIONS.md)
- **Open questions:** [OPEN-QUESTIONS.md](../reference/OPEN-QUESTIONS.md)
- **Roadmap:** [ROADMAP.md](../../../ROADMAP.md)

# PRESCRIPTION PERFORMANCE PROFILE

**Status:** implemented and measured on the deployment target 2026-11-04 on `development`.
Updated 2026-11-05: per-generation `clean_sets` snapshot implemented and A/B rebenchmarked;
§8 statuses clarified.
Updated 2026-11-10: §9 adds an iMac coding-host re-run of the resolver and programme forecast;
the ODROID-C4 figures in §2–§8 are unchanged.
Updated 2026-11-18: §11 records four Python-side hot-path changes and their measured effect;
the ODROID-C4 figures in §2–§9 are unchanged and §11 has no deployment-target numbers yet.
No prescription behaviour changed.

> **Updated 2026-12-25.** The measured-test e1RM calibration cache described below was removed
> with the calibration feature; the historical measurements are retained as a record.
**Workload:** deterministic resolver build for 2026-11-04, squat, target field 30 minutes
(minimum-session trimming not applied), resolver enabled, against the owner's local database
(552 sessions). Seven prescribed items.
The 2026-11-05 A/B below uses the current 375-session database with the same seven-item output.

**Hardware:** Hardkernel ODROID-C4, 4× ARM Cortex-A55, 3.7 GB visible RAM, Linux aarch64,
Python 3.13.5. All benchmark results in §2–§8 were produced on this machine; §9 is a
separately labelled re-run on the iMac coding host.

## 1. Baseline method

- Wall and CPU time: `time.perf_counter` and `resource.getrusage`.
- Function-level profile: `cProfile` on `resolver.build_resolved`.
- Query count and peak memory: SQLite trace callback and `tracemalloc`. These add substantial
  overhead, so they are reported separately and are not used as latency measurements.
- Baseline is commit `312d1ef` in a detached worktree; the optimized tree is the current
  `development` branch. Both read the same database snapshot and use the same prescription
  inputs.

## 2. Baseline and result

| Run | Wall | CPU | Notes |
|---|---:|---:|---|
| Baseline `build_resolved` | **133.15 s** | **131.86 s** | commit `312d1ef` |
| Optimized `build_resolved` | **42.13 s** | **41.72 s** | current development, same ODROID-C4 |
| Reduction | **68.4%** | **68.4%** | 3.16× faster; same 7 items, same order |
| 2026-11-05 A/B, no snapshot | **46.19 s** | **45.69 s** | current 375-session DB; direct _build_resolved |
| 2026-11-05 A/B, snapshot | **35.41 s** | **35.06 s** | same DB and same 7 items; public build_resolved |
| Snapshot reduction | **23.3%** | **23.3%** | 10.78 s wall / 10.63 s CPU |

The optimized path returned the same item list:

```text
box_jump, ssb_squat, bench_press_narrow, back_extension,
dumbbell_row, lying_leg_curls, ab_wheel
```

The 42.13 s optimized figure predates the per-generation `clean_sets` snapshot (§4.7);
the snapshot is implemented and rebenchmarked here. The 2026-11-04 42.13 s figure used a
552-session database and is not directly comparable to the 2026-11-05 A/B, which holds the
current 375-session database and the seven-item output constant: 46.19 s without the snapshot
vs 35.41 s with it (CPU 45.69 s vs 35.06 s).

Peak traced memory on the optimized run: **21.1 MB**. The traced run recorded **311 SQL
statements**. The trace callback and `tracemalloc` made that run slower (172.9 s) and were not
used for the latency comparison.

## 3. Profile findings

Baseline `cProfile` time was 251.98 s; optimized `cProfile` time is 78.57 s. Profile overhead
is high, so use the ratios, not the absolute values.

| Stage / function | Baseline | Optimized | Finding |
|---|---:|---:|---|
| `beam.search` | 239.9 s | 67.3 s | four full evaluator builds |
| one `evaluate_assignment` | 60.0 s | 16.8 s | repeated volume/schedule/config work |
| `volume_budget.report` | 161.4 s | 15.1 s | called 12 times; schedule dominated |
| `schedule.next_session_type` | 156.1 s | 9.5 s | 12 calls, now 11 cache hits |
| YAML `safe_load` | 82.2 s | 14.7 s | config/policy re-parsing |
| `e1rm_calibration` | 18.0 s | 11.4 s | repeated identical factors |
| `vbt_calibration.calibrate` | 13.3 s | below top | repeated identical frame |
| `settings_registry.snapshot` | 15.2 s | 1.2 s | immutable config snapshot |

The dominant structural inefficiency was **four complete sequential evaluator builds**, each of
which recomputed the same rolling schedule, volume report inputs, settings and calibration data.
The scheduler was being asked for the same next session type repeatedly because each
`volume_budget.report` call asked again.

## 4. Implemented optimizations

1. **Per-connection schedule memoisation** (`prescribe/schedule.py`)
   - Caches the complete `next_session_type` choice, not just availability.
   - Key includes the connection, date, prior types, SQLite `data_version`, `total_changes`,
     and the session-template/resolver-policy file mtimes.
   - Eliminated 11 of 12 expensive schedule calculations in the benchmark.
   - Largest single contribution: removes roughly 140 s from the baseline profile.

2. **Immutable settings-registry snapshot cache** (`settings_registry.py`)
   - Cached by the exact config file set, mtime and size.
   - Profile writes do not invalidate it; config edits do.
   - Page/profile writes still rebuild the effective feature settings.

3. **Resolver policy parse cache** (`prescribe/resolver_policy.py`)
   - Parsed policy objects are keyed by YAML body and digest; validation is not bypassed.

4. **E1RM factor cache** (`features/e1rm_calibration.py`)
   - Keyed by connection, date, window, effective calibration/decay config, SQLite
     `data_version` and write count.
   - Returns immutable `LiftCalibration` rows; measured-test or settings writes invalidate it.

5. **VBT calibration cache** (`features/vbt_calibration.py`)
   - Keyed by a SHA-256 digest of the enriched DataFrame, effective params and method version.
   - Different rows or parameters never reuse a result.

6. **Spinal-defaults cache** (`settings_registry.py`)
   - Cached by the programme rule file mtime/size.

7. **Per-generation clean-set snapshot** (`store/queries.py`, `prescribe/resolver.py`)
   - `resolver.build_resolved` opens one scoped snapshot; nested `clean_sets` calls with
     identical filters share one query/frame across the four complete evaluator builds.
     `build_prescription` also opens it for the flagged Rust build, so the full-history
     read, context, exposure and minimum-shape windows share one query; a cached superset
     answers narrower date/exercise filters by slicing.
   - The snapshot is build-scoped, invalidated by SQLite `data_version`/write count, and
     returns defensive deep copies so a caller cannot mutate the cached frame.
   - No cross-request cache and no change to exercise choice, load arithmetic, readiness,
     safety validation or persistence.
   - 2026-11-05 A/B on the current 375-session database: direct no-snapshot build **46.19 s**
     (CPU 45.69 s) vs public build **35.41 s** (CPU 35.06 s), both returning the same seven
     items in the same order.

8. **YAML parser and session-types parse cache** (`utils/yaml_files.py`,
   `prescribe/templates.py`) — shared config parsing uses LibYAML's safe loader when
   available, and the session-types document is cached by its exact body so finalist
   validation does not reparse it. See §15.

9. **Exporter history-frame reuse** (`prescribe/rust_export.py`, `prescribe/engine.py`)
   - The flagged exporter derives its group, continuity and candidate-day history rows
     from the build's already-loaded clean-set frame instead of running its own
     clean-set queries. The frame carries the same effective-velocity and flag data.
   - A live-data document build fell from **2.34 s** to **0.99 s** (accessory) and
     **1.87 s** to **0.94 s** (squat) with the frame supplied; the documents compared
     equal.

10. **Build-scoped parsed-collections cache** (`utils/exercise_collections.py`,
    `prescribe/engine.py`) — `parse_collections` is memoised for the identical
    document/entities/registry/patterns objects across one build. The scope opens in
    `build_from_inputs` and `build_from_view`; entries hold their source objects, and
    no cache outlives the build.

11. **Fast canonical JSON** (`prescribe/canonical.py`) — plain JSON-like trees use a
    direct encoder that emits byte-identical canonical bytes; special floats, non-string
    mapping keys, decimals, frames and other non-plain values use the general
    `canonical` path. The preview snapshot/hash stage fell from about **1.52 s** to
    **0.56 s** (accessory) and **1.88 s** to **0.69 s** (hinge). Previews still return
    the full `input_hash`; the optimization keeps the hash and changes only its encoder.

Together the settings, policy, E1RM, VBT and spinal caches took the cProfile result from
113.89 s to 78.57 s (the first schedule cache took the baseline 251.98 s to 113.89 s).

No change was made to exercise choice, load arithmetic, readiness, safety enforcement, evaluator
selection, persistence or append-only writes.

## 5. Cache correctness and invalidation

| Cache | Invalidated by |
|---|---|
| schedule result | DB data version, connection write count, template/policy file changes |
| settings snapshot | any config YAML mtime/size/content set change |
| resolver policy parse | different YAML body/digest |
| parsed config documents | file mtime_ns/size; content-keyed helpers use the exact body/digest |
| session-types entries | exact session-types body (an edit is a new body) |
| e1RM factors | DB data version/write count, date/window or calibration/decay config change |
| VBT calibration | different frame content, params or method version |
| spinal defaults | programme rule file mtime/size |
| clean_sets snapshot | DB data version/connection write count; end of the generation build; filters are part of the key |
| existing browser prescription cache | unchanged; seven-day browser cache, cleared on start/discard |

Correctness rule: caches only return immutable values or values treated as read-only. Database
writes are detected through SQLite state; config writes through file stamps/content. A cache is
never allowed to make a stale readiness, training-history, suitability or settings value
authoritative.

## 6. Parallelism assessment

**Recommendation: do not add multiprocessing now.**

The remaining four evaluator builds are nominally independent, but on the ODROID-C4:

- each process would need its own SQLite connection and a copy of the in-process context;
- the work includes Python/NumPy/pandas objects that would need pickling or re-derivation;
- worker startup, memory replication and deterministic result merging would add complexity;
- the authoritative selection, load solving and safety validation must stay sequential;
- the end-to-end path is already hidden behind the polled prescription job, so a long build no
  longer causes a browser failure.

The measured sequential result is a **3.16× speedup** on the target ODROID-C4 without
concurrency risk. Parallelism is not justified by the remaining profile, and a process backend
would be premature on a 4 GB device.

**Global CPU-job admission:** resolver preview, Workflow prescription and programme forecast
share one process-wide semaphore. Admission and job registration happen under the same lock;
the worker thread starts only after the lock is released; a second CPU-heavy request gets a
409. This keeps one expensive build at a time on the four Cortex-A55 cores.

**VBT cache isolation:** cached calibration results are deep-copied on store and retrieval, so
a caller mutating `targets` or `excluded` cannot affect a later result.

## 7. ODROID-C4 deployment guidance

These numbers were measured on the target hardware: **Hardkernel ODROID-C4**, 4× Cortex-A55,
3.7 GB visible RAM, Linux aarch64, Python 3.13.5. The observed **21 MB peak** is well within
4 GB, and the workload is CPU-bound rather than memory-heavy. The historical optimized build
is 42.13 s on this machine, down from 133.15 s; the current same-DB A/B is 46.19 s without the
snapshot and 35.41 s with it.

Use the existing polled Workflow/Settings job path. Do not add workers by default. If the
remaining 42 s is still unacceptable, the next candidate is reducing the resolver beam's
full-evaluation count. The shared immutable clean-set snapshot is now implemented (§4.7); a
broader generation context remains a candidate, not a commitment. Do not add processes or
persistence complexity by default.

## 8. Remaining limitations and status

1. **Acceptable limitation — four full evaluator builds remain.** They are the largest residual
   cost. The four builds are the beam's four complete candidate evaluations; removing them
   would change candidate coverage or selection, not just performance.
2. **Implemented mitigation — repeated `clean_sets` reads.** `resolver.build_resolved` now
   opens a per-generation snapshot (§4.7), so identical clean-set filters are queried once
   across the four evaluator builds. Callers receive defensive copies; the snapshot is
   invalidated by DB state and ends with the build. Measured 2026-11-05 on the current
   375-session database: **46.19 s without the snapshot vs 35.41 s with it**, same seven items.
3. **Informational only — representative benchmark.** The profile uses one date (2026-11-04)
   and one session shape. The historical run used the owner's 552-session database; the
   2026-11-05 A/B used the current 375-session database. Other dates with larger deltas, drops
   or resolver constraints may differ.
4. **Informational only — no process-based parallel backend.** Multiprocessing was assessed and
   rejected: SQLite connections, pickling/re-derivation, deterministic merging and memory on a
   4 GB device outweigh the benefit; one CPU-heavy build runs at a time.
5. **Informational only — hardware/Python-specific numbers.** Benchmarks use the ODROID-C4 and
   Python 3.13.5; re-run after OS or Python upgrades if absolute latency matters.

## 9. iMac coding-host re-run (2026-11-10)

**Not the deployment target.** This section repeats the resolver build and the programme
forecast on the **iMac coding host**. It records local build times and the hardware gap only:
the ODROID-C4 figures in §2 and §7 remain the deployment numbers and are unchanged.

**Hardware:** iMac, Intel Core i5-6500 (4 cores), 8 GB RAM, macOS 12.7.6, Python 3.14.8.
**Database:** a SQLite backup of `data/coach.db` (376 sessions) at a temporary path; the
resolver was enabled on that copy only. The live database was opened read-only for the backup.

### 9.1 Resolver build

Same inputs as §2: date 2026-11-04, squat, `minimum_target_minutes=30`,
`top_set_intent="off"`, public `resolver.build_resolved` with the clean-set snapshot on.

| Run | Wall | CPU |
|---|---:|---:|
| iMac, run 1 | 6.98 s | 6.84 s |
| iMac, run 2 | 6.84 s | 6.72 s |
| iMac, run 3 | 6.74 s | 6.67 s |
| ODROID-C4, 2026-11-05 A/B with snapshot (§2) | 35.41 s | 35.06 s |

All three runs returned the same seven items in the same order as the ODROID run:
`box_jump`, `ssb_squat`, `bench_press_narrow`, `back_extension`, `dumbbell_row`,
`lying_leg_curls`, `ab_wheel`. The iMac database is one session newer (376 vs 375), so this is
a close re-run, not a byte-identical A/B. The iMac is about **5×** faster — expected of a
desktop Core i5 against four Cortex-A55 cores, and not evidence about deployed latency.

### 9.2 Programme forecast

`features.programme.build_programme` with its fixed path (`use_resolver=False`), start
2026-11-10, three sessions per week, one fresh process per row:

| Horizon | Sessions | Wall | CPU |
|---|---:|---:|---:|
| 2 weeks | 6 | 29.0 s | 28.6 s |
| 4 weeks | 12 | 50.3 s | 49.7 s |
| 26 weeks (maximum) | 78 | 323.0 s | 319.2 s |

Cost grows roughly linearly with session count, with a small shared history load at the start.
DEC-PROGRAMME-09 records "about a minute" for a six-session forecast on an unnamed reference
machine; the iMac completes that horizon in 29 s. The 26-week maximum takes over five minutes
here, which is why the forecast is one background job and the horizon is clamped to 26 weeks
rather than unbounded. These session builds use the fixed path; the resolver figures in §9.1 do
not apply to them.
## 10. Intelligence capability latency — ODROID direct run (2026-11-18)

**Method.** `tools/intelligence_benchmark.py --db data/coach.db --runs 30`, direct (in-process)
execution on the ODROID-C4, against the live production database opened with `mode=ro` and
`PRAGMA query_only` (379 sessions, 8,009 clean sets, 231 MB). Five warm-ups and 30 measured
requests per capability; all eleven capabilities returned `ok` 30/30 with no errors. The run
overlapped one real write (the phone's recovery-HRV sync), so the figures include a live writer.
p95 sat within 1–2 % of p50 everywhere: the work is CPU-bound and deterministic, not IO-jittery.

| capability | p50 ms | p95 ms |
|---|---:|---:|
| `get_prescription` | 1.2 | 1.7 |
| `get_exercise_progression` | 24.4 | 25.7 |
| `get_vbt_analysis` | 33.6 | 37.1 |
| `get_adherence_analysis` | 59.3 | 60.6 |
| `compare_training_periods` | 137.7 | 143.7 |
| `get_programme_block_summary` | 207.5 | 209.6 |
| `get_longevity_assessment` | 433.4 | 437.2 |
| `get_readiness_history` | 434.4 | 437.8 |
| `get_training_overview` | 578.1 | 593.7 |
| `get_weekly_review` | 595.3 | 600.7 |
| `get_session_details` | 4,350.8 | 4,498.4 |

**Where the longevity call goes** (same machine, ten requests each): `activity_summary` 98 ms,
`latest_vo2max` 0.1 ms, `volume_budget.headroom` 319 ms, whole assessment with patterns 421 ms,
time-in-zone alone 191 ms.

**Findings and follow-ups.**

1. **Time-in-zone was the defect and is fixed.** It loaded all 590,289 heart-rate samples to answer
   a 28-day question (the window holds 25 workouts and 4,882 samples): 11,078 ms p95. Scoping the
   sample query to the window took it to 191 ms (`66f48d9`). The per-year report still loads the
   full corpus by design, because it spans every year.
2. **`get_session_details` remains the only tool that makes a chat turn feel slow** (4.5 s; two
   `RuleContext` builds plus `workout.summary`). Unchanged here and unrelated to longevity.
3. **Three quarters of the longevity call is the weekly volume budget.** `BudgetConfig.load`
   re-parses YAML on every call and `report()` builds a full future projection the advice never
   reads. Not optimised: one call per Today open or chat turn does not justify it. The cheap lever
   if that changes is a per-file-mtime config cache, then a lighter current-status query.
4. **These are direct-mode figures.** The tool descriptions carry HTTP figures from 2026-11-14;
   the 437 ms direct entry stays as recorded, because MCP has no consumer today and the HTTP
   variant would refine a tool description nothing reads. Refresh it only if MCP acquires a client. The transport is named per row in `intelligence/latency.py`.
5. HTTP adds 10–15 % on this hardware (readiness: 377 ms HTTP vs 434 ms direct), so the two
   transports are not interchangeable when comparing.
6. **A day with no available session type was far slower than the figures above (2026-12-08).**
   The no-session path explains the failure instead of returning a type, and it built five
   whole-history `RuleContext`s (four in `main_lift_availability`, one in `_availability_detail`)
   only to read `block_week_index`: 12.2 s for `next_session_type` on the production database,
   and 118 s for the last of the phone's retried requests once they queued. Eligibility now reads
   the ramp week from `dated_state` and shares one candidate catalogue, injury signal, ratings and
   dwell snapshot across the four identities; the same machine measured `main_lift_availability`
   at 212 ms and `next_session_type` at 443 ms. The figures in this section were taken on a date
   where the volume budget was the cost and this path was not exercised, so the two are not
   directly comparable.

## 11. Python hot-path work (2026-11-18)

**Status:** implemented and confirmed on the ODROID-C4 on 2026-11-18 (§11.5).
The MacBook figures in §11.2–§11.4 located the work; §11.5 is the deployment result.

### 11.1 Method

The owner's database was not opened. The benchmark database is synthetic, built from the
checked-in taxonomy and session templates: **407 sessions and 9,160 clean sets**, deliberately
close to the production shape in §10 (379 / 8,009). Same inputs as §2–§9: date 2026-11-04,
squat emphasis, `minimum_target_minutes=30`, `top_set_intent="off"`, resolver enabled.

Calibration: the baseline build is **2.47 s p50** here against 27.77 s p50 for the same build
on the ODROID-C4 (§11.5), so this host is about **11×** the C4 for the untouched path. The
synthetic database over-weights the two cached paths, and §11.5 shows the deployed gain is
smaller than the local one. The local figures are used for locating the work, not as a
latency claim.

### 11.2 Where one build went (baseline)

| Phase | Share |
|---|---:|
| Four full `build_prescription` evaluations (the beam) | **91 %** |
| `candidate_pools` | 8 % |
| fingerprint, snapshot validation, policy load | 1 % |

Deterministic counts inside those four builds:

- **195 SQL statements**, with **5 ms** of `sqlite3` C time. The database is not the bottleneck.
- **19.6 M Python calls.** `cProfile` attributes 37 % to pandas object access, 29 % to PyYAML,
  21 % to `strength_coach` itself and 0.3 % to C extensions.
- **899 `DecayConfig.load` calls** (one per prescribed item per candidate build) for one file.
- **5 `History.load` calls**: a clean-set query plus `derived.enrich` over the whole record, five
  times, for the same past.
- **16 `spinal_exposures` recomputations**, each walking every working set with `itertuples`
  (2.65 M `ExtensionArray.__getitem__` and 2.65 M `__iter__` calls per build).

### 11.3 Changes

| Commit | Change |
|---|---|
| `aca8459` | `DecayConfig` parsed once per (path, mtime, size); the object is frozen and scalar-only, so it is shared. |
| `c63b9e7` | The beam's four evaluations share one `History`. It is passed beside `inputs`, not inside it, so the prescription input fingerprint still describes the request. |
| `1b14e71` | `spinal_exposures` groups in column space. Every working row still counts as a set, intensity still averages only rows carrying load and e1RM, and `skipna=False` keeps one missing ratio poisoning its group mean. |
| `0cb8d7a` | `utils/yaml_files` caches a parsed config document per (path, mtime, size); each loader still builds its own frozen dataclass from it. The constitution was already content-hash cached and is unchanged. |

### 11.4 Measured effect on the coding host

| Tree | p50 | Change |
|---|---:|---:|
| baseline | 2.465 s | — |
| + decay-config cache | 2.195 s | −11 % |
| + shared `History` | 1.826 s | −17 % |
| + grouped spinal exposures | **1.575 s** | −14 % |
| all three | **1.575 s** | **−36 % (1.57×)** |

The steps are sequential, not additive: the `History` change removes work the other two also
touch. The config cache (`0cb8d7a`) leaves this path essentially unchanged (117 YAML parses per
build versus 129); its effect is per request in a long-lived process, see §11.5.

Output was identical at every step: the same seven items in the same order, the same set counts,
spinal cost/headroom and warnings on 2026-11-04, 2026-06-10 and 2025-12-03.

### 11.5 On the ODROID-C4 (deployment target)

Same harness, same live database (379 sessions), same inputs, two measured runs each, against
the source database opened read-only and backed up with SQLite's backup API. `d7181d6` is the
commit before this work; `e826867` is the current `development`.

| Run | `d7181d6` | `e826867` | Change |
|---|---:|---:|---:|
| Resolver build, p50 | 27.77 s | **23.71 s** | **−14.6 % (1.17×)** |
| Resolver build, min | 27.72 s | 23.67 s | −14.6 % |
| Forecast, 2 weeks / 6 sessions, p50 | 43.54 s | 40.16 s | −7.8 % |

The prescribed items were identical in both runs (`box_jump, ssb_squat, bench_press,
back_extension, dumbbell_row, lying_leg_curls, ab_wheel`).

A second round took the same harness on the same database after four more changes (look up
group means in a dict instead of `Series.get` on a MultiIndex; eleven more config loaders through
`utils/yaml_files`; the e1RM calibration report memoised per database state; `prior_to` views
memoised on the context):

| Run | before (`e826867`) | after (`3e4ca8e`) | Change |
|---|---:|---:|---:|
| Resolver build, p50 | 23.71 s | **16.64 s** | **−30 %** |
| Forecast, 2 weeks / 6 sessions, p50 | 40.16 s | **22.06 s** | **−45 %** |

Cumulative against the pre-work commit `d7181d6`: resolver **27.77 s → 16.64 s (−40 %, 1.67×)**,
two-week forecast **43.54 s → 22.06 s (−49 %, 1.97×)**, same seven items throughout.

`resolver.full_evaluations` (default 4, range 1–4, settings-profile) now exposes how many beam
finalists are evaluated; the beam width is unchanged and the value is recorded in
`generated_session.beam_config`. Lowering it trades selection coverage for speed and is a
coaching decision, not an optimisation; the default keeps the behaviour measured above.
The snapshot records both the configured limits and the limits of the attempt that produced the
winner (`beam_config_used`), plus `search_attempts` when a truncated search without a feasible
finalist escalated wider before succeeding.

Two notes on the numbers:

1. Both are below §2's 35.41 s because the harness warms the process caches with one unmeasured
   build and the input date has moved on; the comparable pair is this table's two columns, not
   this column and §2.
2. The deployed gain is smaller than the 36 % measured locally. The synthetic database is 9 MB
   and carries only training and readiness rows; the live one is 241 MB with app-tracked
   workouts, symptom rows and heart-rate samples, so the work this change does not touch is a
   larger share of the build. The local percentage was a ceiling, not a forecast.

### 11.6 Effect on the capabilities

Warm YAML parses per request, before → after `0cb8d7a`:

| Capability | Parses per request |
|---|---|
| `get_session_details` | 30 → 3 |
| `get_weekly_review` | 5 → 2 |
| `get_training_overview` | 3 → 1 |
| `get_longevity_assessment` | 39 → 14 |

The largest single parse removed was the exercise taxonomy at **67.7 ms per call**, now 0.01 ms.
End-to-end capability timings were not recorded at a quiet enough moment to publish; they are to
be taken with the ODROID run below. The remaining parses are small files and were left alone.

### 11.7 Reproduce

```text
python tools/resolver_benchmark.py --db /path/to/copied/coach.db --runs 5 --forecast-weeks 2
```

The tool copies the database to a temporary directory, enables the resolver on the copy, and
prints cold start, min/p50/p95/max, finalist evaluations, prescription builds, candidate count and
beam truncation plus the prescribed items. Report the machine with the result.

The same harness has a synthetic fixed-history mode, so the corrected WP6 path and the same
builds with the role-quality snapshot disabled can be compared on identical inputs:

```text
python tools/resolver_benchmark.py --synthetic --case secondary_complementarity --runs 10
python tools/resolver_benchmark.py --synthetic --case straight --runs 10
```

It writes JSON, including the environment, the fixture's candidate pools, cold start and
steady-state percentiles. Laptop seconds are not ODROID seconds; the ODROID-C4 measurement is
recorded in §11.9.

### 11.8 Rejected

1. **Rust / PyO3 rewrite.** Only 5 ms of a 2.47 s build is in C (`sqlite3`); the cost is
   redundant work (899 parses, 5 history loads, 16 whole-record scans) that a port would still
   perform. The measured 1.57× came from removing that work in Python, without a second
   implementation of the prescription authority.
2. **Caching the parsed rule document.** Already implemented in `rules/loader.load_document`
   (content-hash keyed); nothing to add.
3. **Multiprocessing.** §6 still stands: one CPU-heavy build at a time, no process backend.

### 11.9 WP6 role-quality closeout (2026-11-21)

The WP6 corrective closeout changed the role-quality class computation, not the beam, candidate
cap or evaluation budget. The reproducible comparison is the synthetic
`secondary_complementarity` case (a full main + secondary + accessory fixture with two
finalists): the corrected path and the same builds with `role_quality.snapshot` disabled report
the same finalist evaluations and prescription builds, so the delta is the snapshot cost rather
than a search-width change.

Measured 2026-11-21 on the MacBook (macOS-27.2.1 arm64, Python 3.15.2, 8 CPUs) and on the
ODROID-C4 (Linux 6.18.44 aarch64, Python 3.13.5, 4 CPUs), one cold build then the steady-state
runs shown, single process, no CPU pinning:

| Host | Case | Corrected p50 / p95 | Same builds, role-quality snapshot disabled | Finalists / builds |
|---|---|---|---|---|
| MacBook | `secondary_complementarity` | 0.218 / 0.224 s | 0.204 / 0.210 s | 2 / 2 |
| MacBook | `straight` (10 runs) | 0.072 / 0.075 s | 0.058 / 0.061 s | 2 / 2 |
| ODROID-C4 | `secondary_complementarity` | 3.183 / 3.194 s | 3.018 / 3.144 s | 2 / 2 |
| ODROID-C4 | `straight` (10 runs) | 1.128 / 1.214 s | 0.921 / 1.179 s | 2 / 2 |

Cold-start times were 0.263 s / 0.112 s on the MacBook and 3.775 s / 1.730 s on the ODROID-C4
for the full and straight cases. Percentiles use nearest-rank with the stated n; with n=10 the
p95 is the maximum sample. The corrected path is measured before the snapshot-disabled baseline
in each report, so the delta is an indicative snapshot cost, not a paired estimate. The ODROID
was otherwise quiet during the run (load average 0.06, 36 C, ondemand governor) but is also the
running backend server. These are measurements on the named hosts, not deployment guarantees.
The historical two-finalist row of 1.21/1.24 s recorded during the original WP6 work is not
reproduced by a checked-in p95 benchmark and is not a current guarantee.

## 12. Resolver fingerprint and production benchmark (2026-12-17)

**Status:** implemented and measured on the ODROID host; not a deployment guarantee.

### 12.1 Finding

The resolver fingerprint (`prescription_input_fingerprint`) walked the whole
`EvaluationInputs` through `canonical()`, embedded that tree in a payload, then canonicalised the
payload again. After the core-boundary work the evaluation inputs carry the gathered
configuration and the derived frames, so this became the largest single Python component of a
build. The existing benchmark called `resolver.build_resolved` with a bare `EvaluationInputs`, so
it skipped the adapter's gathered documents and that fingerprint; its synthetic fixture also
lacked the now-required session target and could not run at all.

### 12.2 Change

- `canonical_digest()` hashes one component's canonical JSON body.
- `prescription_input_fingerprint` canonicalises each material component once and puts its
  SHA-256 digest in a primitive-only envelope; the fingerprint version is
  `prescription-input-v5`. The covered inputs, selection rule and prescription output are
  unchanged; the resolver golden hashes did not move.
- `tools/resolver_benchmark.py` times `engine.build_prescription`, the adapter the server calls,
  in both real and synthetic mode. Its synthetic fixture appends a profile with
  `max_session_minutes=120`, and the report reads beam counts from the prescription's resolver
  notes.

### 12.3 Measurement

Same host (Linux 6.18.67, aarch64, Python 3.13.5, 4 CPUs), same database copy, date 2026-11-04,
squat. `fingerprint_s` is an instrumented single build; the production build is the same run.

| Measurement | Before | After |
|---|---:|---:|
| Production build, cold (instrumented single run) | 38.53 s | 31.45 s |
| Fingerprint inside that build | 10.50 s | 3.50 s |
| Benchmark steady-state p50 | not comparable | 22.57 s (2 runs; 20.57–24.57 s) |

The earlier direct-resolver p50 (18.1 s in a pre-change run) is not comparable: it called the
resolver directly and gathered the derived inputs again per finalist. The after-change rows are
one cold run plus two steady-state runs, not a paired estimate, and the host also runs the
backend server. What remains in the fingerprint is the per-cell canonical serialization of the
derived and history frames; §14 implements the vectorised frame content digest.

## 13. In-process prescription result cache (2026-12-17)

**Status:** implemented; in-process only; measured on the ODROID host but not a deployment
guarantee. The key and timings below are historic; §14 replaces the key with the frame-aware
document digest.

### 13.1 Change

`build_from_inputs` now memoises its result in a bounded eight-entry process cache. The key was
the SHA-256 of `PrescriptionInputs.fingerprint()` plus the cache-scheme version and the package
version. Initially only non-selection builds were cached, because selection applied live rule
context that the document did not carry; since 2026-12-18 selection reads through the document's
view too and is cached (`DEC-RESOLVER-48`). A hit returns the same frozen prescription and appends the calibration
targets the miss produced to the caller's sink, so the adapter's idempotent
`persist_calibration` still runs. A process restart, or a changed document, never reuses an
entry. The benchmark clears the cache before each measured build so its numbers remain
uncached-engine numbers.

### 13.2 Measurement

Same ODROID host, database copy, date 2026-11-04, squat, resolver enabled:

| Measurement | Time |
|---|---:|
| Uncached production build with the cache in place (miss) | 36.18 s |
| Cached repeat of the same document (hit) | 10.90 s |
| Production build before this change (§12, no cache) | 31.45 s |

The miss adds the document fingerprint to the previous build: the fingerprint is a canonical walk
over the document, about 3.5 s here (the same document fingerprint is 7.8 MB of canonical JSON).
The hit still gathers the document (about 3.6 s warm) and computes the fingerprint (about 3.5 s).
At these numbers the cache wins once roughly one in five builds repeats the exact document.
The interactive resolver preview endpoint calls the resolver without building a
`PrescriptionInputs`, so it is not covered until it uses the document adapter. Reducing the
document fingerprint cost (for example with a vectorised frame content digest) improves both the
miss and the hit.

## 14. Frame-aware content digest (2026-12-17)

**Status:** implemented; measured on the ODROID host, not a deployment guarantee.

### 14.1 Change

`canonical.content_digest()` is a versioned content identity (`CONTENT_DIGEST_VERSION =
"prescription-content-v1"`). Non-frame structure keeps the canonical type tags and mapping
ordering. A DataFrame is hashed from its schema, index and bulk column values: numeric, boolean
and datetime arrays are hashed as normalised little-endian bytes with a separate missing-value
mask; categoricals use their codes and dtype metadata; string columns use pandas' vectorised
value hash under the versioned scheme; object columns use a type-tagged byte encoding that keeps
`None`, `NaN`, `pd.NA` and `NaT` distinct. Dtypes outside the supported set fall back to the
canonical JSON frame digest. The canonical JSON serializer and saved document format are
unchanged.

`PrescriptionInputs.digest()` returns this digest. The engine result cache keys on it (cache
scheme `prescription-result-v2`), and the resolver input hash is now `prescription-input-v6`,
composing the same content digests. Selection builds remain uncached, and the interactive
preview endpoint still has no input document.

The prescription result key also carries a digest of the full declared-break, postponement and
scheduled-decision ledgers plus the symptom rows through the session's next morning for a
deload-bearing build (issue #125), because those raw facts are not in the input document. A
caller-supplied precomputed deload outcome is folded into the key too.

### 14.2 Measurement

Same ODROID host, database copy, date 2026-11-04, squat, resolver enabled. These are single
instrumented runs, not paired statistics:

| Measurement | Canonical JSON path | Frame-aware digest |
|---|---:|---:|
| Document fingerprint / digest | 3.78 s (7.78 MB body) | **0.94 s** |
| Resolver input fingerprint inside a build | 3.50 s | **0.92 s** |
| Cache miss, production build | 36.18 s | **24.90 s** |
| Cache hit, same document | 10.90 s | **8.17 s** |

The cache miss is now lower than the pre-cache build (31.45 s in §12), so the result cache no
longer carries a miss penalty. The string-column path uses pandas' vectorised hash; a pandas
upgrade that changes that value must bump `CONTENT_DIGEST_VERSION` and update the pinned digest
test.

## 15. YAML loader and session-types parse cache (2026-12-30)

**Status:** implemented; measured on the ODROID host, not a deployment guarantee.

### 15.1 Change

`utils/yaml_files.py` now uses PyYAML's LibYAML-backed `CSafeLoader` when the installed
PyYAML provides it, falling back to the pure-Python `SafeLoader`; both reject arbitrary
object tags. The existing `(path, mtime_ns, size)` document cache is unchanged. The direct
config parsers in the rules loader, resolver policy, settings registry, feature loaders,
template validation and exercise-admin reads use the shared safe parser. Read-only loaders
that previously parsed on every call (modalities, measurements, strength relationships,
config inventory and symptom attribution) now use the stamp-keyed file cache.

`prescribe/templates._session_type_document` now caches the validated parsed document by
its exact body. `hinge_day_by_session_type` used to reparse the full session-types YAML on
every call; finalist validation and the Rust exporter call it repeatedly within one build.
An edited body is a new cache key, so an edit is never served from the previous parse.

No YAML files are pre-generated. The shipped YAML remains the single source, and the
existing generated catalogue files are unchanged.

### 15.2 Measurement

ODROID host (aarch64, 4 CPUs, Python 3.13.5, PyYAML 6.0.3). The parse figures are for the
47 shipped config files read up front, so they measure PyYAML parsing rather than file I/O;
the two loaders produced identical parsed values for every file.

| Measurement | Before | After |
|---|---:|---:|
| Parse all 47 config files | 3.93 s (`SafeLoader`) | **0.53 s** (`CSafeLoader`) |
| `hinge_day_by_session_type`, first call | 365–374 ms per call | **52 ms** |
| `hinge_day_by_session_type`, repeated call | 365–374 ms per call | **0.02 ms** (cache hit) |

These are config-loading measurements, not a full resolver benchmark; no selection or safety
behaviour changed.

## 16. Cheaper fingerprints and history loading in Rust builds (2027-01-02)

**Status:** implemented and measured on the ODROID, except 16.4, which is not yet measured there.

### 16.1 Finding

On the ODROID (`development` at `d0d5e78`, real database) a prescription took 6.6–8.9 s, of
which the Rust core took 0.5–1.6 s. Python work was the rest. A profile on synthetic history put
about half of it in two fingerprints of data the build already held.

### 16.2 Change

- The snapshot's `input_hash` (audit only; nothing compares it) hashes the document with the C
  JSON encoder and sorted keys. Recipe `rust-resolver-input-v2`.
- `content_digest()` is now `prescription-content-v2`. Plain nodes are encoded directly, and
  object columns of plain scalars are encoded in bulk. The flag-off resolver composes these
  digests, so its input hash is `prescription-input-v9`.
- The clean-set frame is built from tuples. RIR class, flags and e1RM applicability are worked
  out once per distinct value. The exporter converts history rows by column.
- The exposure report reads the hard-set days once instead of once per group and window.

Sections 14.1 and 14.2 describe the earlier digest.

### 16.3 Measurement

Cloud x86-64 machine, synthetic 160-session history (8,439 sets, about 25,000 repetition
velocities), squat, fixed seed. CPU time of the Python work alone, with the core's answer
replayed; three alternating fresh processes, each the median of six builds:

| Version | Python CPU time |
|---|---:|
| Before | 591, 668, 844 ms |
| After | **349, 365, 365 ms** |

Plans for all five session types were identical apart from `input_hash` and its version. Freezing
start-up objects out of garbage collection was tried and dropped: collection is about 10 ms of a
build.

ODROID, real database, median of three builds (`tools/config_timing.py`), `d0d5e78` against
`d0f1342`:

| Session | Before | After | Of which core |
|---|---:|---:|---:|
| squat | 8,355 ms | **6,335 ms** | 959 ms |
| hinge | 8,918 ms | **6,792 ms** | 1,535 ms |
| bench_squat | 7,052 ms | **4,805 ms** | 556 ms |
| bench_hinge | 6,999 ms | **4,761 ms** | 521 ms |
| accessory | 6,616 ms | **4,633 ms** | 458 ms |

### 16.4 The weekly panel no longer forecasts

The ODROID profile put 1.9 s of a 9.7 s profiled squat build in `week_panel_from_store()`. It ran
the full weekly report, whose forecast of later sessions runs the Python scheduler with its own
history load, injury signals and core calls. The panel read none of that forecast. The panel and
the report now share one function for the week's position, and the panel stops there.

Three smaller costs went with it: ISO weeks are formatted once per training day, the effort rule
looks only at single-repetition sets when it searches for maximal singles, and session rows skip
the missing-value test for plain text and integers.

Plans for all five session types were byte-identical to `d0f1342` on a synthetic 100-session
history with the weekly budget on. The scheduler choice was cached per database revision, so the
saving falls mainly on the first build after a write; the ODROID figure is pending.

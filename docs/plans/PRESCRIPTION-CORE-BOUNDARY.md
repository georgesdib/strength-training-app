# Prescription core boundary — plan

**Status:** WP1–WP4 complete 2026-12-13, with one WP3 deliverable clause unmet (§5, WP3 note).
WP5 superseded — see §5. No open questions (§10). **Addendum 2026-12-18:** the selection
exception is closed; see §12.
**Branch:** `development` (server repository; the work landed on `rust-port`, merged and the
branch deleted 2026-12-14).
**Scope:** server-only. No iOS change, no contract change, no Rust.

**Summary of what shipped.** The engine is a function of an explicit input document.
`build_prescription(conn, ...)` gathers that document and delegates to `build_from_inputs`, which
needs no connection: `DocumentView` is a second implementation of the `StoreView` read seam whose
values come from the document. A CLI and an import guard cover the entry point, and a benchmark
against the pre-refactor tree found no regression in work done. Behaviour is unchanged: the 27
golden hashes and 9 resolver hashes are identical to their pre-refactor values.

## 1. Purpose

Make the prescription engine a function of its arguments instead of a function of the machine it
runs on.

Today `build_prescription(conn, ...)` looks pure but has three hidden inputs: the SQLite
connection, the `config/` directory on disk, and the system clock. This plan extracts those into
one explicit input document so the engine can be called with data alone.

**This plan does not port anything to Rust.** It is a Python refactor that produces the boundary a
port would need, and that is independently useful without one. See §9 for why it is worth doing on
its own.

## 2. Why now

Three concrete, already-felt costs:

1. **The programme cache's database half is a size/mtime proxy.** `_database_revision` in
   `strength_coach/web/server.py` hashes database file size and mtime because, as its own comment
   says, "hashing every history row would make the key as expensive as the build."

   **The config half is already exact** — `programme_cache_key` hashes config file *contents*
   (`hashlib.sha256((ROOT / relative).read_bytes())`), not mtimes. Only the database half is a
   proxy.

   **The benefit is smaller than it first appears.** Building the input document means reading the
   history, which is most of the cost the comment is avoiding. So this is not "a cheaper key"; it
   is "an exact key at the cost of reading the data." What it buys is skipping the *build* (beam
   search, evaluation, finalist scoring) on a repeat request, and removing the false-hit risk a
   size/mtime key carries when a write does not change file size or mtime granularity.

   This is the weakest of the six benefits in §9 and should not carry the decision on its own.
2. **One CPU slot serialises every build.** `_CPU_JOB_SLOTS = threading.Semaphore(1)` guards
   resolver preview, workflow prescription and programme forecasts, because each is a multi-minute
   CPU-bound build on a four-core ODROID. Identical inputs currently queue behind each other.
3. **Engine tests need a database.** `tests/test_golden_prescription.py` builds an in-memory store
   and imports a fixture frame before it can call the engine; the integration path imports the real
   export, which `tests/conftest.py` documents as taking ~30s, and skips entirely when the raw CSVs
   are absent.

A fourth, smaller benefit: `build_prescription` is called from three places —
`strength_coach/web/server.py`, `strength_coach/web/ios_plan_worker.py` and `strength_coach/cli.py`
— each assembling its own database state. One input document makes "the CLI and the server
disagree" structurally impossible.

*(Corrected during WP4: there are six entry paths, not three — see §5, WP5 reason 1.)*

## 3. Current state

### 3.1 Hidden input 1 — the database

352 `conn` references across 21 files in `strength_coach/prescribe/`. The table below is the
verified WP1 inventory, with reachability from `build_prescription` marked:

| File | `conn` | config | clock | On the build path? |
|---|---|---|---|---|
| `engine.py` | 96 | 0 | 0 | **Yes** — entry point |
| `generator.py` | 57 | 0 | 0 | Yes |
| `volume_budget.py` | 47 | 5 | 0 | Yes |
| `schedule.py` | 38 | 0 | 2 | Partly — `next_session_type` only; the clock is not |
| `resolver.py` | 26 | 0 | 0 | Yes |
| `evaluator_ab.py` | 11 | 0 | 0 | No — experiment tooling |
| `selection.py` | 9 | 2 | 0 | Yes |
| `shadow.py` | 9 | 0 | 0 | Yes |
| `persistence.py` | 7 | 0 | 0 | No — write path |
| `catalogue.py` | 6 | 0 | 0 | Yes |
| `evaluator.py` | 6 | 0 | 0 | Yes |
| `minimum_session.py` | 6 | 2 | 0 | Yes |
| `role_quality.py` | 6 | 2 | 0 | Yes |
| `dwell_ab.py` | 6 | 0 | 0 | No — WP7b experiment harness, test-only |
| `generated.py` | 5 | 0 | 0 | Yes |
| `beam.py` | 4 | 0 | 0 | Yes |
| `fatigue_selection.py` | 4 | 0 | 0 | Yes |
| `constraints.py` | 3 | 0 | 0 | Yes |
| `load_guard.py` | 2 | 0 | 0 | Yes |
| `resolver_settings.py` | 2 | 0 | 0 | Yes |
| `time_fit.py` | 2 | 0 | 0 | Yes |
| `config.py` | 0 | 1 | 0 | Yes |
| `warmup.py` | 0 | 2 | 0 | Yes |
| `selection_tax.py` | 0 | 1 | 0 | Yes |
| `technique_throttle.py` | 0 | 1 | 0 | Yes |
| `undulation.py` | 0 | 1 | 0 | Yes |
| `demand_scope.py` | 0 | 1 | 0 | No — CLI and build tooling |
| `volume_settings.py` | 0 | 1 | 0 | No — web route |
| `resolver_admin.py` | 0 | 0 | 1 | No — admin routes and CLI |

"Not on the build path" means WP3 does not have to thread the boundary through the module. All
four are live code with callers; none is dead.

Fourteen of these import the store directly:

```
constraints.py, dwell_ab.py, engine.py, evaluator_ab.py, fatigue_selection.py,
generator.py, minimum_session.py, persistence.py, resolver.py, role_quality.py,
selection.py, shadow.py, time_fit.py, volume_budget.py
```

`minimum_session.py` additionally imports `sqlite3` directly.

The read surface is small and enumerable — ten query functions:

| Query | Call sites |
|---|---|
| `queries.athlete_profile` | 8 |
| `queries.exercise_suitability` | 7 |
| `queries.sessions` | 6 |
| `queries.clean_sets` | 4 |
| `queries.e` | 2 |
| `queries.volume_exemptions` | 1 |
| `queries.session_clean_sets` | 1 |
| `queries.declared_breaks` | 1 |
| `queries.clean_sets_snapshot` | 1 |
| `queries.athlete_constraints` | 1 |

The write surface is separate and must **not** enter the core:

| Write | Call sites |
|---|---|
| `repositories.append_shadow_decision` | 4 |
| `repositories.append_exercise_suitability` | 2 |
| `repositories.start_run` | 1 |
| `repositories.append_volume_exemption` | 1 |
| `repositories.append_prescription` | 1 |
| `repositories.append_calibration` | 1 |
| `repositories.append_athlete_profile` | 1 |

Settings reads: `settings_profile.feature_settings` (5), `settings_profile.latest` (1),
`settings_profile.resolved_registry` (1), `settings_profile.state` (1). Settings writes
(`settings_profile.save` ×2, `settings_profile.snapshot_prescription` ×1) stay outside.

The boundary does not stop at `prescribe/`. The feature modules the engine calls carry their own
ambient reads, and they are part of the same extraction:

| Feature module | `conn` refs | config reads |
|---|---|---|
| `dwell` | 16 | 0 |
| `high_intensity_exposure` | 13 | 2 |
| `training_day` | 8 | 0 |
| `injury_signal` | 7 | 0 |
| `exposure` | 5 | 1 |
| `test_cadence` | 5 | 1 |
| `prescription_provenance` | 4 | 0 |
| `volume` | 0 | 4 |
| `recent_stress` | 0 | 1 |
| `demands` | 0 | 1 |
| `continuity_calibration` | 0 | 1 |
| `lift_adjustment` | 0 | 0 |
| `injury_preference` | 0 | 0 |
| `vbt_calibration` | 0 | 0 |

That is roughly **64 further `conn` references and 11 further config reads** on top of the 352 and
27 counted above, so the true boundary is about **416 `conn` references and 38 config reads**.

### 3.2 Hidden input 2 — config files on disk

27 file reads across 11 files:

| File | Line(s) | Reads |
|---|---|---|
| `config.py` | 66 | thresholds document |
| `demand_scope.py` | 22 | `variants.v1.yaml` |
| `minimum_session.py` | 41–42 | `minimum-session.v1.yaml` |
| `role_quality.py` | 40, 109 | `resolver-role-quality.v1.yaml` (bytes for digest, then parse) |
| `selection.py` | 39, 104 | `selection-comparability.v1.yaml`, `variants.v1.yaml` |
| `selection_tax.py` | 51 | `selection-tax.v1.yaml` |
| `technique_throttle.py` | 37 | `technique-throttle.v1.yaml` |
| `undulation.py` | 41 | undulation document |
| `volume_budget.py` | 422–439 | `volume.v1.yaml`, `volume.local.yaml` overlay, `volume-indirect.v1.yaml` |
| `volume_settings.py` | 16 | `volume.v1.yaml` |
| `warmup.py` | 34–35 | `warmup.v1.yaml` |

Plus the constitution: `rules/loader.py:115 load_document()` reads
`config/rules/programme.v1.yaml` via `paths.programme_rules_yaml()`.

`paths.config_dir()` resolves through `repo_root()`, so every one of these is an ambient
dependency on the working tree.

### 3.3 Hidden input 3 — the clock

| File | Line | Call | Reachable from `build_prescription`? |
|---|---|---|---|
| `schedule.py` | 66, 89 | `dt.date.today()` | **No** — in `_availability_detail` / `availability` |
| `resolver_admin.py` | 60 | `dt.datetime.now()` | No — admin tooling, out of scope |

The build path calls `schedule.next_session_type(conn, before, ...)` with an explicit date, so the
clock leak is **not** on the build path at all. `for_date` is already an explicit parameter on
`build_prescription`. The clock is therefore the smallest of the three hidden inputs, and the
`schedule.py` rows are an availability-surface concern rather than a core-boundary one.

### 3.4 Caching that must be re-keyed

Four caches. **WP3 established that only one of them actually needed work.**

Three are `lru_cache` decorators, and all three are already keyed on document *content*, not path,
so they are safe for injected documents as they stand:

- `resolver_policy.py:218` — `@lru_cache(maxsize=8)`, keyed on `(body, source_path, digest)`
- `templates.py:94` — `@lru_cache(maxsize=8)`, keyed on `(session_type, source_name, digest, body)`
- `rules/loader.py:130` — `@lru_cache(maxsize=64)`, keyed on content digest

The fourth is hand-rolled and **was** the real ambient dependency:
`schedule.py:247 next_session_type` memoised on database identity, SQLite's data version, the
connection's write count and **template/policy file mtimes**. WP3 added an optional `config_stamp`
parameter, threaded through `volume_budget.report` and `_future_session_types`, so the
core-boundary path can supply the stamp from its injected documents. Callers that pass nothing
keep the file-mtime behaviour.

The `schedule.py` path is reachable from `build_prescription`:
`build_prescription` → `_apply_volume_stage` → `_apply_compensation` → `volume_budget.report` →
`_future_session_types` → `schedule.next_session_type` → `_schedule_stamp`.

### 3.5 What the existing tests actually pin

**The golden hashes cover the fixed-template path only.** `resolver.enabled` now defaults to
`True` (`settings_registry.py`); `tests/test_golden_prescription.py` explicitly disables it, so the
four `GOLDEN_ROWS_SHA256` values pin the fixed-template build. `tests/test_resolver_wiring.py` enables
the resolver but pins no hashes.

This is the single largest gap in the parity harness. The resolver is where most of the `conn`
complexity lives — `generator.py` 57, `volume_budget.py` 47, `resolver.py` 26 — so without a
resolver baseline, WP3 would be threading the boundary through the hardest code with no check that
the output is unchanged.

The resolver is deterministic by construction, so a hash baseline is viable:

- `beam.py:347` — "No wall-clock, random element, or blueprint fallback is used."
- `generator.py:8` — "the same result. No LLM and no randomness participate."

**WP1 closed this gap.** `tests/test_resolver_golden.py` pins nine hashes over the fixed-history
`evaluator_ab` cases, the same synthetic fixtures `tools/resolver_benchmark.py --synthetic` uses.
Verified stable across two consecutive runs and mutation-checked (a deliberately corrupted hash
fails the test).

**The golden fixture is not a usable resolver baseline.** WP1 tried it first and found two
problems, both recorded here so nobody retries it:

1. **Three of four session types produce hashes identical to the fixed-template hashes.** With
   `resolver.enabled: True` on the golden fixture, `squat`, `hinge` and `bench_hinge` all land on
   the same plan as the fixed template, so hashing them adds no resolver coverage at all.
2. **`bench_squat` fails through the resolver on that fixture** —
   `ResolverBuildError: no feasible assignment found among 4 evaluated`. This is a statement
   about *that fixture under the resolver*, not about `bench_squat`. The session type is
   prescribable: it is one of the four golden session types and its fixed-template hash passes.

   **Cause: a fixture gap, not a resolver defect.** The golden fixture sets no exercise
   suitability ratings at all (`grep -c suitability tests/test_golden_prescription.py` → 0), and
   the resolver's generator requires `can_do`/`will_do` eligibility from
   `queries.exercise_suitability`. The `evaluator_ab` fixture appends those rows explicitly,
   which is why the nine resolver baseline cases work. The golden fixture is therefore not a
   usable resolver baseline for any session type, not just this one — which is the same
   conclusion §3.5 reaches from the other direction.

   The beam-width diagnostic in the error message is a red herring: widening the beam does not
   change the outcome, because the missing input is eligibility, not search width.

The `evaluator_ab` cases are the right source because they patch `candidate_pools` and
`ResolverPolicy.load` to force assignments the fixed template would not choose, so the resolver's
own decision path is actually exercised.

### 3.6 What already exists

The codebase has already built a partial version of this boundary:

- `rules/context.py:27` — `History` is a frozen dataclass holding two DataFrames, loaded once and
  passed down. Its docstring explains it exists so the twelve-session forecast does not recompute
  the enriched frame per entry.
- `prescribe/evaluator.py:42` — `EvaluationInputs` is an immutable dataclass holding every build
  argument except `conn`, `for_date`, `session_type` and `template`. Its docstring says it exists
  "to prevent the evaluator and production build from drifting apart."
- `prescribe/persistence.py:69` — the plan is already serialized with
  `json.dumps(plan, sort_keys=True, default=str)` and hashed into `input_hash`.
- `prescribe/resolver.py:418` — a canonical fingerprint already exists over `inputs`,
  `resolved_settings`, `resolver_settings`, `candidate_pools` and `beam_config`.

This plan generalizes `EvaluationInputs` and `History` to cover the whole engine, and promotes the
existing internal serialization to a public contract.

## 4. Target design

### 4.1 The input document

```python
@dataclass(frozen=True)
class PrescriptionInputs:
    """Everything the engine needs, with no ambient dependencies."""

    for_date: str
    session_type: str

    # Dated state, read at or before for_date.
    history: HistoryInputs          # sets + sessions as records
    profile: ProfileInputs          # athlete profile row + resolved registry values
    settings: ResolvedSettings      # flattened settings_profile key/value pairs
    dated: DatedStateInputs         # symptoms, block week index, gap days

    # Static documents, pre-parsed and immutable.
    config: ConfigBundle            # every YAML document the engine reads
    document: RuleDocument          # the constitution
    catalogue: CatalogueInputs      # exercise taxonomy, demands, overrides

    # Derived inputs the caller may precompute and share.
    thresholds: Thresholds
    vbt: CalibrationInputs | None
    undulation: Undulation | None
    template: SessionTemplate | None

    # Build options (unchanged from today's keyword arguments).
    apply_selection: bool = False
    ...
```

### 4.2 The core entry point

```python
def build_from_inputs(inputs: PrescriptionInputs) -> Prescription:
    """Pure: no conn, no file reads, no clock."""
```

`build_prescription(conn, ...)` keeps its signature and becomes a thin adapter:

```
gather from DB + disk  ->  PrescriptionInputs  ->  build_from_inputs  ->  Prescription
```

All three existing call sites keep working unchanged.

### 4.3 The CLI seam

**Removed 2027-01-02** (owner): the command only rebuilt the Python path and nothing called it.
The document build remains; the text below is the original plan.

```bash
python -m strength_coach.prescribe.core < inputs.json > plan.json
```

This is what makes parity testable from outside Python, and what a future port would consume.

### 4.4 The import guard

A test asserts the core module imports none of:

```
sqlite3, strength_coach.store, strength_coach.utils.paths
```

This is what keeps the boundary from eroding. Without it, the next feature reaches for `conn` and
the refactor silently reverts.

## 5. Work packages

### WP1 — Inventory and freeze (2 days) — **complete 2026-12-13**

- Enumerated every `conn`, file and clock read reachable from `build_prescription`, including
  through the feature modules in §3.1, with reachability marked. Recorded in §3.1.
- **Froze a parity baseline for both build paths.** The existing golden hashes cover the
  fixed-template path only (§3.5), so WP1 added `tests/test_resolver_golden.py`: nine hashes over
  the fixed-history `evaluator_ab` cases, reusing `tools/resolver_benchmark.py`'s synthetic
  fixtures. Both baselines are synthetic; no real data is read.
- Verified stability across two consecutive runs and mutation-checked the new baseline.
- **Deliverable:** the §3.1 inventory table and `tests/test_resolver_golden.py`.
- **No behaviour change.** No production file was modified.

**Decisions taken:** both paths, synthetic fixtures only. The golden fixture was tried as the
resolver baseline and rejected — see §3.5 for why.

**Evidence:** `pytest tests/ -m golden` — 27 passed. `pytest tests/test_resolver_wiring.py
tests/test_resolver_policy.py` — 67 passed. `ruff check` clean.

### WP2 — Define the input schema (2 days) — **complete 2026-12-13**

- Defined `PrescriptionInputs` and its nested types in `strength_coach/prescribe/inputs.py`:
  `ConfigBundle`, `CatalogueInputs`, `ProfileInputs`, `DatedStateInputs`, `HistoryInputs`.
- Defined the JSON representation. The canonical form is **not** new: `_canonical` and
  `_dtype_info` were extracted from `resolver.py` into `strength_coach/prescribe/canonical.py`,
  so the fingerprint and the input document share one serializer. Two serializers would drift,
  and a drifted serializer changes a prescription fingerprint without changing a prescription.
  `resolver.py` keeps `_canonical`/`_dtype_info` as aliases, so its call sites are unchanged.
- **Deliverable:** `inputs.py`, `canonical.py` and `tests/test_prescription_inputs.py` (18 tests).
- **No behaviour change.** The extraction is verified by the WP1 resolver baseline: all nine
  hashes are byte-identical after it.

**Decisions taken:** internal seam, not a published contract (versioned by `SCHEMA_VERSION` so a
stored document is rejected rather than misread). One document with nested types, not several.

**Evidence:** `pytest tests/test_prescription_inputs.py` — 18 passed.
`pytest tests/ -m golden` — 27 passed. `pytest tests/test_resolver_wiring.py
tests/test_resolver_policy.py tests/test_resolver_provenance.py tests/test_resolver_settings.py`
— 76 passed. `pytest tests/test_prescribe.py tests/test_prescribe_integration.py
tests/test_prescription_persistence.py tests/test_evaluator.py tests/test_evaluator_ab.py`
— 65 passed. `ruff check` clean.

**Note for WP3:** `HistoryInputs.sets`/`sessions` are typed `Any` because the engine consumes them
as pandas frames and converting them to records would change the arithmetic. The canonical form
handles frames structurally, so the fingerprint is still exact.

### WP3 — Thread the boundary through the engine (3–5 days) — **complete 2026-12-13**

- Add `build_from_inputs`; make `build_prescription` an adapter.
- Replace `conn` parameters with injected inputs, file by file, starting with the leaf modules
  (`warmup`, `selection_tax`, `technique_throttle`, `undulation`, `volume_settings`) and finishing
  with `engine.py` and `resolver.py`.
- Re-key the four caches (§3.4) onto injected documents.
- **Deliverable:** the core has no `conn`, no file reads, no clock. **Met for `conn` and the
  clock; not met for file reads** — see the note after phase 18, and the follow-up plan it
  names.
- **Behaviour must be byte-identical.**

**Decisions taken (2026-12-13):**

- **Commit granularity:** a few larger commits — leaf modules, then engine, then resolver. The
  golden test runs after each.
- **Adapter timing:** late. Leaf modules migrate first; `build_from_inputs` and the adapter land
  once the core is clean.
- **History frames:** decide during WP3, once the frames' actual use is visible.
- **Unrelated bugs:** fix if trivial and clearly safe, otherwise report and leave.

**Risk accepted with the late adapter:** the boundary is not exercised end-to-end until the
adapter exists, so a mistake in the document's shape would not surface until the last phase. The
golden test still runs after every phase, so a behaviour change is caught immediately; what is
delayed is proof that the *document* is sufficient. If the leaf-module phases go smoothly, moving
the adapter earlier is the cheaper correction.

**Progress (2026-12-13).** Five phases landed; the WP is not complete.

1. Leaf config loaders (`warmup`, `selection_tax`, `technique_throttle`, `undulation`) gained
   `from_document`, with `load()` delegating.
2. The remaining prescribe configs (`Thresholds`, `MinimumSessionConfig`,
   `RoleQualityConfig`, `ComparisonConfig`, `SelectionConfig`) gained the same method.
3. The schedule memo became injectable: `next_session_type` and `_schedule_stamp` accept a
   `config_stamp`, threaded through `volume_budget.report` and `_future_session_types`. Of the
   four caches in §3.4 only this one read a file; the other three key on document content.
4. The feature layer became document-loadable: `DeloadConfig`, `VolumeConfig`,
   `E1RMCalibrationConfig`, `DecayConfig`, `CalibrationConfig` (continuity), `ModelConfig`
   (fatigue), `CadenceConfig`, `ExposureConfig` and `BudgetConfig` each gained
   `from_document`. `VolumeConfig` and `BudgetConfig` take the indirect-volume document as a
   second argument; `BudgetConfig` additionally takes the profile budget overlay, copied before
   merging so an injected document is never mutated.
5. `FeatureSettings` resolution split in two: `features_from_documents(values, overrides,
   config, *, profile_id, budget)` is pure, and `feature_settings(conn, on_date, *, config=None)`
   gathers the row, registry and budget and delegates. `ConfigBundle` grew the seven documents
   this needs (`deload`, `decay`, `calibration`, `continuity`, `fatigue`, `test_cadence`,
   `exposure`) and `SCHEMA_VERSION` moved to `prescription-inputs-v2`.
   `prescribe/gather.py` is the file-reading adapter that builds a `ConfigBundle`.

6. One gathered configuration per build. `build_prescription` accepts `config`, `features`
   and `budget` (all optional, all derived from one `ConfigBundle`) and threads them through
   `_resolve_build_mode`, the drop-branch decision, the fixed-path body and every candidate
   evaluation: `EvaluationInputs` carries the three, so the resolver reads the config directory
   once per build instead of once per assignment. `resolver._prescription_input_hash` now hashes
   the settings the build actually used rather than a fresh copy, which also removes a drift
   risk. The technique-throttle and minimum-session stages take the injected document too.

7. Two more documents joined `ConfigBundle`: `schemes` and `exposure_ratio` (the descriptive
   acute:chronic config, not the high-intensity guard). `SCHEMA_VERSION` moved to
   `prescription-inputs-v3`. The engine's scheme pick and exposure trim now read them.

8. The adapter's dated and historical halves exist: `gather.history_inputs`,
   `gather.dated_state_inputs` and `gather.profile_inputs` build the document's nested types
   from a connection, and tests assert they equal what the engine reads today. The catalogue
   half waits on deciding what `CatalogueInputs.taxonomy` means (taxonomy entities or the raw
   catalogue document), so it is not guessed.

9. `prescribe/store_view.py` defines `StoreView`, the read-only surface the core is allowed to
   use: the ten queries the build actually calls, plus the resolved settings, budget, resolver
   settings and the feature decisions that need a date. It has no `execute`, cursor or write
   method, so an arbitrary query cannot be reached by accident. Every method delegates to the
   existing implementation, which is what keeps the conversion behaviour-preserving.
10. The one write inside a build is lifted out. `_persist_calibration` split into
    `calibration_id_for` (pure), `calibration_row` (pure) and `persist_calibration` (adapter).
    `_attach_vbt_targets` appends targets to a `pending` sink instead of writing;
    `build_prescription` persists them only when it is the outermost caller. The resolver passes
    one shared sink, so candidate evaluations record rows without any of them writing mid-search —
    and a build that raises leaves no row behind.

11. The three remaining build-path documents are carried as their **exact text**, because each
    stamps a SHA-256 of those bytes into the prescription: `session_types`,
    `resolver_policy` and `rule_document` joined `ConfigBundle` (`prescription-inputs-v5`).
    `SessionTemplate.from_document`, `ResolverPolicy.from_text` (already present) and
    `rules.loader.load_document_text` build from them; the engine's fixed path uses the
    injected copies for its template, rep ranges, constitution and top-set policy.

12. The catalogue half has a shape and a gatherer: `CatalogueInputs.taxonomy` holds the raw
    `catalogue.v1.yaml`, `CatalogueInputs.overrides` holds the athlete's field-wise taxonomy
    overrides plus the catalogue exception list, and `Taxonomy.from_document` builds the
    taxonomy from both (with `load` delegating). `gather.catalogue_inputs()` produces it.

**Evidence (phases 1–12):** `pytest tests/test_feature_documents.py` — 13 passed.
`pytest tests/test_prescription_inputs.py tests/test_settings_profile.py tests/test_prescribe.py
tests/test_evaluator.py tests/test_prescribe_integration.py` — 96 passed.
`pytest tests/ -m golden` — 27 passed. `pytest tests/test_resolver_wiring.py
tests/test_resolver_policy.py tests/test_resolver_settings.py tests/test_resolver_provenance.py`
— 77 passed. `ruff check` clean.

13. `StoreView` carries the whole read surface the build needs. The raw SQL that had no named
    query moved verbatim: `queries.last_completed_workout`, `completed_workout_plans`,
    `prescription_item_history`, `last_session_before`, `session_dates_between` and
    `measured_override_dates`; `generated.plan_mapping` is the shared plan decoder; and
    `role_quality.previous_choices` is public. `minimum_session._least_trained` no longer
    mutates `conn.row_factory`. `StoreView.from_connection` also accepts precomputed `features`
    and `budget`, so a resolver build still resolves the settings once rather than once per
    candidate.
14. `StoreView` is threaded through the build path, top-down from the engine, with marked
    `store.conn` bridges for each unconverted callee. Converted: `engine` (every stage and the
    four public adapters), `generator`, `volume_budget`, `schedule`, `resolver`, `selection`,
    `constraints`, `time_fit`, `load_guard`, `minimum_session`, `beam`, `evaluator`,
    `role_quality`, `generated`, plus `rules/context.py`'s `RuleContext.from_view`,
    `History.from_store` and `dated_state_from_store`.
15. Every bridge is gone. The `conn`-facing names survive only where an external caller holds a
    connection (`volume_budget`'s public functions, `schedule.next_session_type`,
    `generator.candidate_pools`, `minimum_session.build_resolver_shape`, `beam.search`,
    `History.load`, `engine.build_item`), and each delegates to a `*_from_store` sibling so
    there is still one implementation of every read and every decision. A ratchet test
    (`tests/test_store_view.py::test_the_core_has_no_connection_bridges`) fails if a bridge is
    reintroduced.
16. `build_from_inputs(inputs, *, store=None, pending=None)` exists and `build_prescription` is
    the adapter: gather the document → `build_from_inputs` → persist the pending calibration
    rows when it is the outermost caller. Both entry points share `_build_on_store`.

**Evidence (phases 13–16):** `pytest tests/ -m golden` — 27 passed, hashes unchanged.
`pytest tests/test_resolver_golden.py` — 9 passed, hashes unchanged. `pytest tests/
-p no:randomly` — 2876 passed. `ruff check strength_coach tests` clean.

17. `build_from_inputs` needs no connection. `DerivedInputs` grew every read the build path
    still made, and `DocumentView` is a second implementation of the `StoreView` seam whose
    reads come from the document. Because the modules already read through the view, this was
    a second implementation of one narrow interface rather than a rewrite of `volume_budget`
    and `generator`. `DocumentView` refuses to hold a connection, so a leaked read fails
    loudly instead of silently succeeding.
18. `tests/test_prescribe.py::test_a_document_build_needs_no_connection` builds with the store
    closed and asserts identical items, notes, warnings and issues. That is the boundary's
    actual claim, tested rather than asserted.

**Evidence (phase 17–18):** `pytest tests/ -m golden` — 27 passed, hashes unchanged.
`pytest tests/test_resolver_golden.py` — 9 passed, hashes unchanged. `pytest tests/
-p no:randomly` — 2878 passed. `ruff check strength_coach tests` clean.

**One documented exception, not a gap (resolved 2026-12-18 — see §12).** `apply_selection` could
not run from a document.
`selection.select` takes the build's live `RuleContext` and calls `context.as_of`, which
re-derives dated state from the store for a real safety reason (a context built to a later end
must not leak a future symptom into a past selection). Serving it from a document would mean
running rule evaluation during gathering, inverting the pipeline. Selection is optional, never
defines training policy, and nothing in WP4 needs it, so it stayed adapter-only: the adapter
path supported it, and `build_from_inputs` raised a clear error rather than pretending.

**Resolved 2026-12-18.** The selector now reads through the view; see §12 and `DEC-RESOLVER-48`.

**The deliverable has three clauses. Two are met; the third is not.**

*No `conn`* — met. Zero `store.conn` bridges, held by
`test_the_core_has_no_connection_bridges` with `MAX_BRIDGES = 0`. The `store.conn` occurrences
that remain are inside `StoreView`'s own named reads, which is the seam's implementation.

*No clock* — met on the build path. The two `dt.date.today()` calls are in
`schedule._availability_detail` and `schedule.availability`, the availability helpers the UI
uses; `next_session_type` already requires an explicit date. The third is a filename stamp in
`resolver_admin`, which §8 excludes.

*No file reads* — **not met.** A document build still reads `config/` from disk:

- 40 no-argument `.load()` calls and 26 `exercises.taxonomy()` calls inside `prescribe/`
  — 102 sites across 28 files (`grep -rn '\.load(\|taxonomy()' strength_coach/prescribe`).
- Two are unconditional rather than `config or …` fallbacks, so they run on every build:
  `MinimumSessionConfig.load()` and `Schemes.load()` in `engine.py`.
- `test_a_document_build_needs_no_connection` closes the *store*, not the *config directory*.
  It proves the build has no database dependency; it does not prove it has no ambient one.

This does not block a port, which would supply `config/` from its own resources. It costs
**replay fidelity** — a saved document replayed against a different `config/` yields a different
prescription, silently — and **guard coverage**: 11 files in `prescribe/` reach `utils.paths`,
which is why the §4.4 guard covers three modules rather than the package.

Deferred to `PRESCRIPTION-CONFIG-INJECTION.md`, which inherits this plan's seam and its
no-hash-moves rule. An earlier draft of this paragraph cited "63 sites, mostly `else` fallbacks,
and `Taxonomy.load()` in `catalogue`/`fatigue_selection`"; the counts were stale and those two
consumers call `exercises.taxonomy()`, not `Taxonomy.load()`.

### WP4 — CLI and parity harness (2 days) — **complete 2026-12-13**

- Add the `python -m strength_coach.prescribe.core` entry point.
- Add a parity test that runs the golden fixture through both the old and new paths and asserts
  identical output.
- Add the import guard from §4.4.
- **Deliverable:** parity is a diff of two JSON documents.

**Scope decisions taken before starting (2026-12-13):**

- **The guard is narrow.** It covers `core.py`, `inputs.py` and `canonical.py`, not the whole
  package. A package-wide guard would fail on 27 files: `store_view.py` delegates to
  `strength_coach.store.queries` by design (the approved decision that keeps one implementation of
  each read), and 15 files still read the config directory through `utils.paths`. Those are the
  phase-12 items above. A package guard becomes possible only after the `paths` conversion, which
  was not WP4 scope; that conversion landed with the follow-up plan on 2026-12-15, and the
  package-wide guard now scans both packages.
- **The parity harness has no "old path".** WP3 replaced in place; there is no parallel
  implementation to diff against. The harness compares the CLI's output against an in-process
  build from the same document, and the 27 golden hashes plus the 9 resolver hashes remain the
  behaviour reference. Diffing "old vs new" was written before that was known.
- **`apply_selection` is out of scope** and rejected by the CLI with a clear error. *(Superseded
  2026-12-18: the core CLI still has no flag, but a saved document carrying the option now
  builds; see §12.)*

**WP4 complete 2026-12-13.** `core.py` holds the pure half (gather, build, payload, render) and
`core_cli.py` the adapter that opens the store, so the guard covers a module that is genuinely
free of ambient reads. `tests/test_prescribe_core.py` pins parity, determinism, agreement with
`build_prescription`, and the guard itself; the guard was mutation-checked by adding
`import sqlite3` to `core.py` and confirming the test fails.

**Option 3 landed instead of WP5 (2026-12-13).** A benchmark against the pre-refactor tree
(`2b41570a`, in a worktree) found **no regression**: identical query counts on all three paths —
46 for a fixed build, 819 for a twelve-build forecast, 203 for a resolver search — and no
wall-clock difference outside noise. The cost argument for deferring consumption was therefore
wrong, but so was the case for converting call sites: WP5's Job A buys nothing measurable, and
the full fingerprint (Job B) would make cache *hits* more expensive, since computing the key
requires reading history.

What the work did expose is a live bug in the programme cache key: it hashed four config paths
while the build reads 24 documents, so editing `e1rm-calibration.v1.yaml` — which decides every
prescribed load — left the forecast cache warm. Fixed by hashing the `ConfigBundle` the build
gathers, with `tests/test_programme_cache_key.py` covering a key that had no test at all.

Two drift guards were added before that fix, because it creates a new dependency on the bundle:
`test_gathering_fills_every_document_field` (a field added but not gathered fails) and
`test_the_document_view_refuses_to_fall_back_to_a_connection`. Both are mutation-checked.

**Evidence:** `pytest tests/test_prescribe_core.py` — 6 passed.
`pytest tests/test_programme_cache_key.py` — 5 passed. `pytest tests/ -m golden` — 27
passed, hashes unchanged. `pytest tests/test_resolver_golden.py` — 9 passed, unchanged.
`pytest tests/ -p no:randomly` — 2889 passed. `ruff check strength_coach tests` clean.

### WP5 — Adopt at the call sites — **superseded 2026-12-13**

Original scope: point `server.py`, `ios_plan_worker.py` and `cli.py` at the adapter; optionally
re-key the programme cache on the input document. Deliverable was "one code path, three callers".

**Superseded, for three measured reasons.**

1. **The premise was wrong.** There are **six** entry paths, not three: five direct
   `build_prescription` calls (`web/server.py`, `web/ios_plan_worker.py`, `cli.py`,
   `features/programme.py`, `prescribe/evaluator.py`) plus `cli.py`'s programme subcommand, which
   reaches it through `features/programme.py`. The plan missed the programme path entirely.

2. **Adoption buys nothing measurable.** A benchmark against the pre-refactor tree (`2b41570a`,
   in a git worktree) found identical query counts on every path — 46 for a fixed build, 819 for a
   twelve-build forecast, 203 for a resolver search — and no wall-clock difference outside noise.
   `build_prescription` already calls `build_from_inputs`, so there is one *implementation*
   already; converting callers changes only where gathering happens.

3. **Four of six entry paths reach `apply_selection`,** which `build_from_inputs` then deliberately
   rejects. Converting them would require running rule evaluation during gathering, inverting the
   pipeline. That is a design change with real behavioural risk, for architectural tidiness.

**Update 2026-12-18:** reason 3 no longer applies, because `apply_selection` is document-capable
(§12). Call-site adoption is still undone and was not re-decided here.

The one part of WP5 with a real payoff — the cache key — was done separately and more narrowly
(§5, option 3): the key now hashes the `ConfigBundle` the build gathers instead of a
hand-maintained four-path list that missed twenty of the twenty-four documents the build reads.

**What is left undone, deliberately:** production still calls `build_prescription`, so the
document path is exercised by the CLI, the cache key and the tests rather than by request
handling. If that ever matters, the cheapest route is converting `ios_plan_worker.py` (one of
the two entry paths without `apply_selection`; the other is the internal resolver evaluator), not
all six.

**Total: WP1–WP4 took one session; WP5 not attempted.**

## 6. Risks and mitigations

| Risk | Why it matters | Mitigation |
|---|---|---|
| **Golden hash drift** | `GOLDEN_ROWS_SHA256` in `tests/test_golden_prescription.py` is byte-stable and regenerated only for deliberate prescription changes, with dated provenance comments. Accidental drift is a silent training-policy change. | WP1 freezes the baseline first, for **both** build paths. Every WP ends with the golden test. Any hash change is treated as a bug, not a fixture update. |
| **No resolver parity check** | The golden hashes cover the fixed-template path only (§3.5), and the resolver is where most of the `conn` complexity lives. | WP1 adds resolver hashes before WP3 touches `generator.py`, `volume_budget.py` or `resolver.py`. |
| **Float and `Decimal` round-trip** | `resolver.py:258 _canonical` and `:418` use `json.dumps(..., sort_keys=True, separators=(",", ":"), allow_nan=False)`. `Decimal` appears in the resolver. | Pin the serialization rules in WP2 and test round-trip identity before threading anything. |
| **`deepcopy` of shared parsed YAML** | `volume_budget.py:425` deep-copies because the parsed document is shared and profile overrides are merged into it. | Injected config must be immutable or copied per call. Test that two builds from one input document do not interfere. |
| **`volume.local.yaml` overlay** | The overlay is merged at load time, so it is part of the input, not ambient state. | Include the merged result in `ConfigBundle`; do not let the core re-read the overlay. |
| **`lru_cache` state leak** | Three caches key on path or digest. | Re-key onto injected documents in WP3; add a test that two different configs in one process do not collide. |
| **Scope creep into writes** | The append-only repositories are called from the same modules. | The core is read-only by construction; writes stay in the adapter. The import guard covers `strength_coach.store` entirely. |
| **`schedule.py` clock** | `dt.date.today()` at lines 66 and 89. | Thread the date in; `for_date` already exists as a parameter. |

## 7. Test strategy

Narrowest first:

```bash
# WP1 baseline
.venv/bin/python -m pytest tests/test_golden_prescription.py -q

# WP2 schema round-trip
.venv/bin/python -m pytest tests/test_prescription_inputs.py -q

# WP3 threading, per module
.venv/bin/python -m pytest tests/test_prescribe.py tests/test_resolver_wiring.py -q

# WP4 parity and import guard
.venv/bin/python -m pytest tests/test_prescription_core_parity.py -q

# WP5 call sites
.venv/bin/python -m pytest tests/test_prescribe_integration.py tests/test_resolver_admin.py -q

# Final verification
./check.sh full
```

The existing prescription and resolver suite is the parity harness: 12 test files
(`test_golden_prescription.py`, `test_prescribe.py`, `test_prescribe_integration.py`,
`test_prescription_persistence.py`, `test_resolver_*.py`, and others) already pin the behaviour
this refactor must preserve.

## 8. Out of scope

- Any Rust code, toolchain, crate or FFI. No `cargo` or `rustc` is installed on this machine.
- Any iOS or watchOS change.
- Any change to the server/client contract.
- Any change to prescription behaviour, loads, sets, thresholds or rule semantics.
- The append-only write paths.
- `resolver_admin.py` and the `_ab` experiment modules (`evaluator_ab.py`, `dwell_ab.py`), which
  are tooling rather than the production build path.

## 9. Why this is worth doing without a port

The port is not the justification. The justification is §2, and what the work actually delivered
against each is worth recording honestly:

1. **Exact cache keys — partially.** The config half was already exact; the real find was that it
   covered 4 of the 24 documents the build reads, which is now fixed (§5, option 3). The database
   half is still a size/mtime proxy, and the benchmark in §5 showed why: a document-derived key
   costs a history read, so it makes *hits* more expensive. Delivered narrower than claimed.
2. **Identical inputs stop queueing behind the single CPU slot — not delivered.** Nothing memoises
   a completed build across callers. The seam exists; the sharing does not.
3. **Engine tests stop needing a database — delivered.** `build_from_inputs` needs no connection,
   and `tests/test_prescribe_core.py` exercises the whole build without one.
4. **Call sites collapse to one code path — delivered as one *implementation*, not one caller.**
   Every `build_prescription` call already delegates to `build_from_inputs`. Converting the
   callers is WP5, superseded.
5. **A wrong prescription becomes a replayable document — delivered.** `core.py` renders it, and
   `--pretty` makes it readable.
6. **It finishes a thought the codebase already had — delivered.** `History` and
   `EvaluationInputs` were the precedent; `PrescriptionInputs` is the same idea carried through.

One of six delivered narrower than claimed, one not delivered at all, four delivered. The honest summary:
this bought a testable, connection-free build path and a cache-key fix, not the cache and
concurrency wins §2 opened with.

## 10. Open questions

All five were open when this plan was written. All five are now answered; none is outstanding.

1. **Does the boundary ship as a public contract or an internal seam?**
   **Internal seam.** `PrescriptionInputs` is a Python dataclass set, not a published schema. A
   JSON schema, a `from_json` reader and conformance work were deliberately left out of scope —
   they are the first thing a port would need, and there is no second consumer yet to justify the
   compatibility surface. `core.py --pretty` exists so a document can be inspected by hand.
   The follow-up config-injection plan's WP0 adds that minimal versioned reader and a `--replay`
   command; the internal-seam decision stands (no published schema).
2. **Should the programme cache be re-keyed in this work or deferred?**
   **Re-keyed narrowly, and the broad version rejected.** `programme_cache_key` hashed 4 config
   paths while the build reads 24; editing `e1rm-calibration.v1.yaml` left the forecast cache warm
   and served a stale prescription. `_config_digest` now hashes the gathered `ConfigBundle`. The
   larger idea — a key derived from the whole input document — was rejected on measurement: the
   benchmark in §5 found no query or wall-clock difference between the baseline and the document
   path, so a document-derived key buys a more expensive key rather than a cheaper one. The
   database half of the key remains a size/mtime proxy for the same reason.
3. **Is `PrescriptionInputs` one document or a small set of documents?**
   **One document.** `SCHEMA_VERSION = "prescription-inputs-v6"`. Composition is by field group
   (`ConfigBundle`, `CatalogueInputs`, `ProfileInputs`, `DatedStateInputs`, `HistoryInputs`,
   `DerivedInputs`), which gives the incremental construction a set of documents would have
   offered without splitting the hash surface.
4. **Does the forecast path share one input document across its twelve builds?**
   **No, and it should not.** Four fields vary by date — `dated`, `required_minutes`,
   `same_date_sessions` and `derived` — so a shared whole-document would be incoherent for eleven
   of the twelve builds. What *is* shared is the part that can be: `ConfigBundle` is memoised by
   `yaml_files` on file stamp, so the twelve builds do not re-read `config/`. The benchmark showed
   no memory or work cost left to recover here.
5. **Do the feature modules in §3.1 move behind the boundary, or keep their own `conn` and receive
   a narrower injected input?**
   **Neither needed doing.** `DocumentView` is a second implementation of the `StoreView` seam
   whose values come from the document, so `dwell_counts`, `high_intensity_exposures`,
   `training_days`, `injury_signal`, `exposure_status` and `test_cadence_status` are served from
   the boundary without moving the modules or changing their signatures. Module ownership is
   unchanged.

**Decided:** the WP1 baseline covers both build paths and uses synthetic fixtures only.

**One documented exception (resolved 2026-12-18 — see §12).** `apply_selection` still required a
live store at this point.
`selection.select` takes the build's live `RuleContext` and calls `context.as_of`, which
deliberately re-derives dated state for a real safety reason. Serving it from a document would
mean running rule evaluation during gathering — a behaviour change, not a refactor.
`build_from_inputs` raised if `apply_selection` was set and no store was passed; the adapter
path supported it as before. Four of the six entry paths reach it — `web/server.py`,
`features/programme.py` and both `cli.py` paths; `web/ios_plan_worker.py` and
`prescribe/evaluator.py` do not.

**Resolved 2026-12-18.** Selection now reads through the view; see §12.

## 11. Approval

This is an architectural refactor of the most safety-critical module in the repository, and it
touches the golden-hash path. Per the workspace `AGENTS.md`, it required a plan and owner approval
before implementation. This document is that plan.

**Approved and implemented.** WP1–WP4 landed on `rust-port`; WP5 was superseded by owner decision
after the benchmark recorded in §5. Behaviour is unchanged: the 27 golden hashes and the 9 resolver
hashes are byte-identical to their pre-refactor values, and no hash was re-baselined.

## 12. Addendum — exercise selection from a document (2026-12-18)

**Status: implemented** (`DEC-RESOLVER-48`). The §10 exception is closed: `apply_selection` and
`selection_confirmed` now build from a document with no store. `selection.select_from_store`
reads configuration, dated state, injury, stress, suitability, constraints and history through
`StoreView`; `selection.select` remains a thin live adapter. `RuleContext.as_of_store` keeps the
point-in-time slice and raises when the view is bound to another date, so a document view is the
as-of snapshot rather than a second way to read live state. `DocumentView.selection` is served,
`build_from_inputs` no longer refuses the flags, and the result cache includes selection builds.
The selector's opt-in policy, A/B/C guard, confirmation and output are unchanged, and no document
schema change was needed.

**Evidence.** `tests/test_prescribe_core.py` pins adapter/document parity for a selecting build,
a cold-process replay with config reads poisoned, and a selection-build cache hit;
`tests/test_selection.py` and `tests/test_selection_as_of.py` still pass against the live adapter,
and the resolver still rejects the selection flags. The golden hashes are unchanged.

# Rust resolver experiment (issue #80)

An experiment in implementing the resolver principles differently in Rust.
It does not need to match the Python code or produce the same prescription;
it must follow the same principles. Eventually intended for on-device
(iPhone) and server use; for now it is standalone and judged by the owner
("it works when I say it works"). No production behaviour changes until a
possible P4, and then only on owner approval.

**Status: P0.** The schema, exporter, fixtures and CLI shell are real. The
algorithm is not: `resolve()` validates the schema version and returns a
typed `not_implemented` output with empty diagnostics. Everything in this
document that describes selection, search, loads or the volume ledger is
the *planned* design for P1/P2 unless explicitly marked as implemented.
Do not read planned behaviour as present behaviour.

Canonical reference for the principles:
`docs/technical/methodology/RESOLVER-ALGORITHM.md`. Tracking issue: #80.

## Why this exists

The Python resolver is the production authority. This experiment asks a
different question: if the same principles were implemented from scratch in
Rust — typed quality key, exhaustive-first search, diagnostics as
first-class output, typed infeasibility — would the result be easier to
reason about, faster, and portable enough to run on-device as well as on
the server? Parity with Python output is explicitly **not** the goal;
validity under the principles is. Divergence from Python is data for the
owner's judgement (P3 corpus harness), not a failure by default.

This is a narrower revival than `docs/plans/RUST-RESOLVER-PORT.md`, which
planned a full prescription-build sidecar (parity by validity, Python
adapter, shadow rollout) and was deferred on 2026-12-18 with no work
package active. That plan ported the whole build reachable from
`build_from_inputs`; this experiment is the resolver algorithm only —
selection, loads and volume — reimplemented from principles, free to
differ. The deferred plan's rollout ideas (shadow mode, validity guard,
fallback) are retained as the possible P4 here, nothing more.

## Principles

These are the contract. Code that violates one is wrong even if its output
looks plausible.

### Keep exactly

- **Finite explicit candidate pools.** Nothing outside a slot's pool can
  be chosen. The pool is input, not something the core invents or widens.
- **Hard feasibility before soft comparison.** Lexicographic hierarchy, no
  composite score. A weighted score could let a good stimulus number
  outvote a spinal-cap breach; a lexicographic key cannot.
- **One owner per signal.** Dwell owns repetition/variation; the evaluator
  owns specificity, exposure, suitability, complementarity, coverage and
  stimulus-to-fatigue. No signal is scored twice by two layers.
- **Missing data is neutral/unknown, never optimistic.** Unknown tax is
  not cheap, unknown spinal cost is not zero, an unknown e1RM basis never
  becomes an invented load, an unrated candidate is not assumed suitable.
  In the schema this is `Option::None` / `DemandLevel::Unknown`, distinct
  from every rated value.
- **Non-determinism is acceptable** (owner decision, 2026-12-26).
  Reproducibility from input is **not** required. An optional dwell seed
  (`settings.dwell.seed`) can pin the draw for tests, but the schema does
  not promise that the same input yields the same output.

### Keep the principle, change the mechanism

- **Dwell.** Python uses a bounded factor + deterministic SHA-256 draw +
  demote-last-choice: three mechanisms for one job. Planned Rust
  mechanism: one pseudo-random tie-break within pattern class, weighted by
  dwell count, recorded in diagnostics. Seeded in tests, free otherwise.
  Cap semantics carry over: candidates at/above `settings.dwell.target`
  rotate out, unless every candidate is at the cap, in which case the
  pool is kept whole with a warning.
- **Role quality.** The hierarchy is hard-coded as types — a typed quality
  key with derived `Ord` — so adding a criterion in the wrong place is a
  visible type change. Only criterion *order* per role is configurable
  (`settings.role_quality_criteria`). Class values are code, not YAML.
- **Search.** Exhaustive-first with hard-constraint pruning and
  lexicographic bounding; a node budget (`settings.node_budget`) is the
  safety valve and reports `budget_bound` in diagnostics when it binds.
  Beam search only as a bounded fallback if exhaustive proves intractable.

### Drop / demote

- **The old additive score fallback** in the quality key. If every
  principled component ties, rank cost + stable catalogue order is the
  honest tie-break.
- **Suggestion-only candidates.** The core sees only assignable
  candidates; preview filtering is adapter work. (In P0 the exporter still
  exports unrated candidates with `suitability: null` plus the eligibility
  settings that say what that means — see stubs.)
- **Fingerprint/snapshot attachment.** Provenance is the caller's job. The
  core returns assignment + diagnostics; whoever persists it stamps
  fingerprints. Keeps the core pure and the on-device story clean.

### Add

- **Typed infeasibility output.** Either a valid assignment, or which hard
  constraint made it infeasible and for which slot
  (`InfeasibleConstraint`). The caller decides the fallback; the algorithm
  never quietly improvises.
- **Diagnostics as first-class output.** Every exclusion with its reason,
  the dwell ordering, search statistics and the quality-key breakdown must
  be reconstructible from the output document alone.
- **Property tests as spec** (from P1): never chooses outside the pool,
  hard constraints never violated, choose-one exactly-one, missing-data
  neutrality, seeded-mode reproducibility when a seed is supplied.

## Architecture

Three layers, one dependency direction:

1. **`resolver-core`** — pure, no I/O, no clock, no filesystem, no
   database. Input document in, output document out. Eventually intended
   to compile unchanged for on-device (static lib / XCFramework) and
   server (sidecar). Dependencies: `serde` / `serde_json` only.
2. **`resolver-cli`** — thin binary: JSON on stdin, one JSON document on
   stdout, human diagnostics on stderr, typed error documents and
   documented exit codes (below). Server-sidecar and corpus-harness entry
   point.
3. **Adapters (later, only if the owner says it works)** — Python sidecar
   caller + validity guard + fallback; Swift/UniFFI bindings. Not part of
   P0–P3.

Supporting pieces:

- `schema/resolver-input.schema.json`,
  `schema/resolver-output.schema.json` — hand-written JSON Schemas
  mirroring the Rust types. A core test checks required top-level fields,
  candidate facts and output statuses stay in sync; schemas document the
  contract for non-Rust consumers, Rust types are the authority.
- `fixtures/` — synthetic session input + P0 output stub. Invented data
  only; real history is never committed.
- `../tools/export_resolver_input.py` — Python exporter (adapter) that
  resolves a real input document from database and config. Read-only. Its
  output contains real history-derived facts: keep local, never commit.

The core never reads YAML, SQLite or the clock, and never interprets
config. Everything arrives resolved in the input document — the seam a
phone adapter would need as much as the server.

## Input document reference

Schema version 1 (`schema_version: 1`). Unknown versions are rejected with
a typed error, never guessed. Unknown fields are rejected everywhere
(`deny_unknown_fields`): a field the core does not understand is a schema
mismatch, not something to silently ignore.

"Resolved" means the exporter/adapter has already applied config, history
and policy to produce a plain fact. Nothing in the document requires the
core to re-derive meaning from raw config.

### Top level

| Field | Type | Semantics |
|---|---|---|
| `schema_version` | integer | Must be `1`. Checked before the rest of the document is decoded. |
| `session` | object | Which session is being resolved. |
| `slots` | array | Slots in template order. |
| `choose_one_groups` | array (default `[]`) | Alternative slot groups; exactly one per group emitted. |
| `constraints` | object | Hard constraints and targets for this session/week. |
| `settings` | object | Dwell, search budget, criteria order, eligibility, injury preference, warm-up, time. |

### `session`

| Field | Type | Semantics |
|---|---|---|
| `date` | string `YYYY-MM-DD` | Session date; a document label, core does not read the clock. |
| `session_type` | string | E.g. `squat`, `hinge`, `bench_squat`, `bench_hinge`. Opaque beyond diagnostics. |

### `slots[]`

| Field | Type | Semantics |
|---|---|---|
| `id` | string | Slot id, unique within the session (e.g. `squat_main`). |
| `role` | enum | `main` \| `secondary` \| `accessory` \| `power`. Drives role-quality criteria. Power = intent/quality, not a load target. |
| `essential` | bool | Non-negotiable session structure; gates warm-ups via `settings.warmup.apply_to_essential`. |
| `scheme` | object | Prescription for whoever fills the slot. Belongs to the slot alternative, not the exercise. |
| `permitted_patterns` | array of string | Patterns allowed to fill this slot. Hard eligibility (`pattern_not_permitted`). |
| `previous_exercise_id` | string \| null | Exercise performed in this slot last completed session of same type. Feeds specificity; `null` neutral. |
| `candidates` | array | Finite explicit pool in catalogue order (final tie-break). **Raw:** ineligible candidates stay in with excluding facts, so core owns eligibility and diagnostics name every exclusion. Nothing outside may be chosen. |

### `slots[].scheme`

| Field | Type | Semantics |
|---|---|---|
| `sets` | integer | Working sets. |
| `reps_low` / `reps_high` | integer | Rep range; seconds for time-based candidates. |
| `rir_low` / `rir_high` | integer \| null | RIR target range; `null` for power/quality-stop. |
| `rest_seconds` | integer \| null | Rest between sets; feeds time estimate. |
| `load_source` | enum | `e1rm` \| `double_progression` \| `bodyweight`. |
| `power` | bool | Power scheme: intent/quality, not load target. |
| `quality_stop` | string \| null | Stop rule for power work instead of RIR, when configured. |

### `slots[].candidates[]`

`null` always means unknown, never a default.

| Field | Type | Semantics |
|---|---|---|
| `exercise_id` | string | Canonical id; history keys off it. |
| `pattern` | string \| null | Fine taxonomy pattern; `null` unclassified, eligibility decides. |
| `family` | string \| null | Coarse pattern family from registry, if known. |
| `volume_group` | string \| null | Weekly ledger group its sets count towards, if any. |
| `primary_muscles` | array of string | Feeds complementarity/redundancy. |
| `main_lift` / `primary_compound` | bool | Taxonomy flags. |
| `loadable` | bool | External load can be prescribed. |
| `time_based` | bool | Scheme reps are seconds. |
| `spinal_cost` | number \| null | Base cost of one exposure; `null` unknown, never zero. P1 decision: how session cost charges against cap (Python rule scales by sets). |
| `selection_tax` | object \| null | `axial`/`systemic`/`skill`/`rom`, 1–3. `null` unrated, never assumed cheap; no less-taxing claim either way. |
| `demands` | map → enum | Per dimension (`axial_spinal`, `trunk_stability`, `technical`, `local_muscular`, …): `unknown`\|`low`\|`moderate`\|`high`. Dimension-specific claims, not a fatigue score, not comparable across dimensions. |
| `dwell_count` | integer | Completions since last rotated out; vs `settings.dwell.target`. |
| `last_choice_date` | string \| null | Most recent chosen/performed date, if known. |
| `suitability` | object \| null | `can_do`/`will_do`/`feels_bad`. `null` unrated ≠ any rating; eligibility settings define meaning. |
| `vetoed` / `veto_reason` | bool / string\|null | Hard constraint veto + reason for diagnostics. |
| `injury_excluded` | bool | Active injury link exclusion. Hard, not preference. |
| `pattern_disabled` | bool | Pattern disabled in registry. Hard exclusion. |
| `e1rm_basis` | object \| null | `kg`, `quality`, `age_days` (nullable), `selector`. `null` unknown; load never invented — output load `null` with reason. |
| `load_increment_kg` | number \| null | Rounding increment, if loadable/known. |
| `equipment` | string \| null | **Stub: always `null`** in P0 (no taxonomy field). |

### `choose_one_groups[]`

`id` (unique) and `slot_ids` (alternatives in template order). Exactly one
alternative emitted with its own scheme/essential/pool; coverage and
volume count only the chosen one. A slot belongs to at most one group.

### `constraints`

| Field | Semantics |
|---|---|
| `required_patterns` | Pattern keys that must be covered by distinct slots. Hard; never silently dropped. |
| `spinal.cap` / `spinal.spent` | Weekly spinal cap (hard veto) and cost already spent — authoritative Python rule output, resolved by exporter. |
| `volume.groups[]` | Per group `target_sets`, `done_sets` this week. Fractional sets are real. |
| `volume.band_low/high_total_sets` | Total weekly band session should land inside; band gate is first lexicographic component. |
| `volume.tolerance` / `band_min_sets` | Band tolerance fraction (e.g. 0.10); minimum per-group half-width in sets. |
| `time_target_minutes` | Planned target or `null`. Soft: over-target is a quality component, not feasibility. |
| `top_set.intent` | `off`\|`preferred`\|`required`. Required-unsatisfied ranks below applied. |
| `top_set.backoff_percent` | Back-off load fraction of top set, e.g. 0.85. |
| `top_set.fallback_above_rir` | Ceiling for top-set RIR. |

### `settings`

| Field | Semantics |
|---|---|
| `dwell.target` | Cap: at/above rotate out unless all are. |
| `dwell.tau` / `dwell.probability` | Weighting scale / exploration probability carried from Python. |
| `dwell.seed` | Optional seed pinning draw for tests; absent = free draw. Reproducibility not required. |
| `node_budget` | Search safety valve; reports `budget_bound`. **Stub placeholder** 200,000 from exporter. |
| `role_quality_criteria` | Criterion order per role (`main`/`secondary`/`accessory`). Only order configurable; hierarchy/class values are code. |
| `eligibility.require_can_do` | `can_do=false` hard-excludes. |
| `eligibility.unrated_mode` | `confirm` (suggestion-only) or `exclude`. |
| `eligibility.will_do_blocks` / `feels_bad_blocks` | Whether those ratings block assignment. |
| `injury_preference.*` | Soft regional penalty, never filter/feasibility: `enabled`, `active_regions`, `level_values` (level→risk), `region_weights` (region→dimension→weight). Weights only when enabled. |
| `warmup.*` | `enabled`, `percents` ramp fractions, `reps` per rung, `bar_kg`, `bar_reps`, `apply_to_essential`. |
| `time.set_seconds` / `warmup_estimate_minutes` | Time-estimate constants. |

## Output document reference

Tagged by `status`. First two variants are the real contract; third is
the P0 placeholder.

### `status: "resolved"` (planned, P1/P2)

| Field | Semantics |
|---|---|
| `schema_version` | Output version, currently `1`. |
| `assignment[]` | Per emitted slot: `slot_id`, `exercise_id`, `sets`, `reps_low/high`, `rir_low/high`, `load_kg` (null unknown + `load_unknown_reason`, never invented), `warmups[]`, `top_set` or null. |
| `assignment[].top_set` | `status` (`applied`\|`not_applicable`\|`fallback`\|`unsatisfied`\|`blocked_by_design`), machine-readable `reason`, `top_set` set-group, `back_offs[]` set-groups. |
| `volume_ledger[]` | Per group: target, done-before, session, after, band low/high, `position` (`under`\|`within`\|`over`). |
| `time_estimate_minutes` | From schemes, rest, time settings. |
| `diagnostics` / `warnings[]` | Below. Warnings: `code`, `message`, optional `slot_id` — structured first, prose second. |

### `status: "infeasible"` (planned, P1)

No valid assignment under hard constraints. `infeasibility`:
`constraint`, optional `slot_id`, `detail`; plus diagnostics/warnings.
Constraint values: `no_eligible_candidate`,
`required_pattern_uncovered`, `spinal_cap`, `choose_one_unsatisfiable`,
`volume_band`, `time_target`, `top_set_intent`,
`search_budget_exhausted`. Successful output (CLI exit 0), not an error:
caller decides fallback.

### `status: "not_implemented"` (P0, current)

`schema_version`, `phase` (`"P1"`), `message`, empty diagnostics/warnings.
Exists so schema/exporter/CLI/fixtures are real before the algorithm.
Removed when P1 lands.

### Diagnostics

Every variant; empty by construction in P0.

| Field | Semantics |
|---|---|
| `exclusions[]` | Every excluded candidate: slot, exercise, `reason`, optional detail. Reasons: `pattern_not_permitted`, `pattern_disabled`, `constraint_veto`, `injury_excluded`, `cannot_do`, `will_do`, `feels_bad`, `unrated`, `dwell_cap`. |
| `dwell_ordering[]` | Per slot eligible candidates in dwell order, `seed_used`, `all_at_cap` (pool kept whole). |
| `search` | `nodes_visited`, `assignments_evaluated`, `node_budget`, `budget_bound`, `exhaustive`. |
| `quality_key` | Lexicographic comparison component-by-component in order — no composite score, this *is* the comparison: `band_inside`, `top_set_intent_satisfied` (null off/n/a), `role_classes[]` (criterion classes in configured order, higher better, missing = neutral), `volume_error` (null not computable), `time_over_target_minutes`, `injury_load` (0–1, null no active region), `warning_count`, `rank_cost`. Null unless resolved. |

### Error document

Input rejection, emitted by CLI shell / returned by `run_json`:

```json
{"status":"error","error":{"code":"unsupported_schema_version","found":99,"supported":[1]}}
{"status":"error","error":{"code":"invalid_input","message":"..."}}
```

- `unsupported_schema_version`: version present but unsupported (including
  non-integer `"1"`). Checked before body decode. Rejected, never guessed.
- `invalid_input`: bad JSON, missing version, missing/mistyped/unknown
  fields.

Infeasibility is not an error and never uses this shape.

## Schema versioning policy

- One integer `schema_version` for input and output; currently `1`.
  `SUPPORTED_SCHEMA_VERSION` in `resolver-core` is source of truth.
- Unknown versions: typed rejection listing supported versions. No
  best-effort decode, no compatibility shim.
- Unknown fields rejected (`deny_unknown_fields`): silently ignored field
  = silent semantics change.
- Additive changes within a version are not assumed safe. Meaning change
  or required-field add/remove ⇒ bump version and update in same PR: Rust
  types, both JSON Schemas, fixtures, exporter, this README. Schema-sync
  test catches required-field/candidate-fact drift, not semantic drift.
- Exporter and core version together in this repo; another host's adapter
  must send a supported version or handle typed rejection.

## Exporter

`tools/export_resolver_input.py` resolves a real input document for one
date/session type. Read-only (`mode=ro`, `PRAGMA query_only=ON`), nothing
written, no production change.

Reuses production paths so document cannot quietly disagree with Python
resolver: template/policy/catalogue/registry/roles/permitted patterns/raw
pools from `prescribe.generator`; suitability/dwell/last-used/vetoes/
injury/previous choices via `StoreView`; spinal cap/spent from feature
settings + authoritative weekly rule; volume from weekly panel; e1RM
basis from production load-base selector. Private `generator` helpers are
reused deliberately; public boundary is possible follow-up refactor.

```sh
python tools/export_resolver_input.py --db /path/to/coach.db \
    --date 2027-01-04 --session-type squat --out /tmp/resolver-input.json
```

Options: `--db`, `--date`, `--session-type
{squat,hinge,bench_squat,bench_hinge}` (required); `--seed N` pins dwell
seed; `--node-budget N`; `--out PATH` (default stdout).

**Privacy:** real-DB output contains real history-derived facts. Local
file only, never commit. Fixtures synthetic. Fails loudly if no
session-time target recorded rather than inventing one.

## CLI

```sh
cargo run --manifest-path rust/Cargo.toml -p resolver-cli \
    < rust/fixtures/session-input.json
```

One JSON document stdin → one JSON document stdout. Human diagnostics to
stderr; stdout always machine-readable. No arguments defined in P0.

| Exit | Meaning | Stdout |
|---|---|---|
| 0 | Output produced, incl. `not_implemented` (P0) and `infeasible` (P1+). | Output document |
| 2 | Input rejected. | Error document |
| 1 | I/O failure (stdin/stdout/serialisation). | Nothing guaranteed; stderr message |

## Fixtures

`fixtures/session-input.json`: synthetic full session (invented data,
incl. choose-one group), parses under `deny_unknown_fields`, validates
against input JSON Schema. `session-output-not-implemented.json`: exact P0
output; core test asserts `resolve()` reproduces it. Exporter test checks
synthetic-DB output shape matches what core parses. Shared contract
example for Rust/Python/future Swift — keep synthetic.

## Tests, lints, CI

```sh
cargo test --manifest-path rust/Cargo.toml --locked
cargo clippy --manifest-path rust/Cargo.toml --all-targets --locked -- -D warnings
cargo doc --manifest-path rust/Cargo.toml --no-deps
```

Clippy `all`+`pedantic` workspace lints; test modules allow pedantic.
Tests: round-trips, version rejection (unknown/non-integer/missing),
unknown fields, fixture end-to-end, schema sync, CLI behaviour.

CI: `rust resolver` job in `.github/workflows/ci.yml` (owner-added in
`b4c21cdf`) runs cargo test + clippy, stable toolchain, cargo cache.
Triggers unchanged: workflow runs on `main` PRs/pushes per branch policy,
so Rust lane does not run on `development` pushes until policy changes.

## Relationship to Python resolver

Python remains production authority (`resolver.py`/`generator.py`/
`beam.py`/`evaluator.py`/`role_quality.py`; `RESOLVER-ALGORITHM.md`):
pools, dwell, bounded beam, lexicographic evaluator building finalists
through full prescription pipeline. Rust keeps principles, changes
mechanisms above, consumes resolved facts instead of reading
config/history — the seam a phone adapter needs too.

No integration until possible P4: nothing in production calls Rust;
exporter read-only. P3 compares validity/divergence, not identity. P4
only on owner approval: shadow flag, Python validity guard, fallback.

## Phases

- **P0 (this):** schema (types + JSON Schema), exporter, fixtures, CI job.
  `resolve()` returns typed `not_implemented`.
- **P1:** eligibility + dwell + exhaustive search + evaluator (selection;
  loads stubbed), property tests. Removes `not_implemented`.
- **P2:** loads (Epley inversion, rounding), top-set/back-offs, warm-ups,
  volume ledger, time, minimum-session rules.
- **P3:** corpus harness vs Python: validity + divergence categories,
  sample sessions for owner judgement.
- **P4 (owner approval only):** shadow integration, validity guard,
  fallback; adapters belong here or later.

Each phase a PR to `development`.

## Known P0 stubs / open modelling questions

- `equipment` always null: no taxonomy field.
- `node_budget` placeholder 200,000; right budget is P1 measurement.
- Candidate `spinal_cost` base per exposure vs Python set-scaled rule;
  session charging against cap is P1 decision.
- Readiness, deload, minimum-session shaping, top-set blockers not
  exported: normal template session only.
- Suggestion-only filtering adapter work; unrated exported
  `suitability: null` + eligibility settings. Whether core should ever see
  suggestion-only candidates is P1 (principle says no).
- Exporter reuses private `generator` helpers; public boundary follow-up.
- No algorithm yet: diagnostics types exist, nothing populates beyond
  empty.

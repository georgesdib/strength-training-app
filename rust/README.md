# Rust resolver experiment (issue #80)

An experiment in implementing the resolver principles differently in Rust.
It does not need to match the Python code or produce the same prescription;
it must follow the same principles. Eventually intended for on-device
(iPhone) and server use; for now it is standalone and judged by the owner
("it works when I say it works"). No production behaviour changes until a
possible P4, and then only on owner approval.

Canonical reference for the principles:
`docs/technical/methodology/RESOLVER-ALGORITHM.md`.

## Principles

Keep exactly:

- Finite explicit candidate pools; nothing outside the pool can be chosen.
- Hard feasibility before soft comparison; lexicographic hierarchy; no
  composite score.
- One owner per signal (dwell owns repetition/variation; the evaluator owns
  specificity/exposure/suitability/complementarity/coverage/
  stimulus-to-fatigue).
- Missing data neutral/unknown, never optimistic.
- Non-determinism is acceptable: reproducibility from input is **not**
  required. An optional dwell seed (`settings.dwell.seed`) can pin the draw
  for tests, but the schema does not promise that the same input yields the
  same output.

Keep the principle, change the mechanism:

- **Dwell:** one seeded-or-free pseudo-random tie-break within pattern
  class, weighted by dwell count, recorded in diagnostics (collapsing the
  Python bounded factor + deterministic draw + demote-last-choice).
- **Role quality:** hierarchy hard-coded as types (derived `Ord` on a typed
  quality key); only criterion order is configurable. Class values are
  code, not YAML.
- **Search:** exhaustive-first with hard-constraint pruning; a node budget
  is the safety valve, reported via the `budget_bound` diagnostic. Beam
  only as a bounded fallback if exhaustive proves intractable.

Drop/demote: the old additive score fallback (rank cost + stable order is
the tie-break), suggestion-only candidates (core sees only assignable
candidates; preview filtering is adapter work), and fingerprint/snapshot
attachment (the caller's job).

Add: typed infeasibility output (which hard constraint, for which slot —
the caller decides the fallback; the algorithm never quietly improvises),
diagnostics as first-class output (every exclusion with its reason, dwell
ordering, search stats, quality-key breakdown), and property tests as spec
(from P1).

## Layout

Three layers, one dependency direction:

1. **`resolver-core`** — pure, no I/O, no clock. Input document → output
   document. Eventually compiles unchanged for iPhone (static
   lib/XCFramework) and server (sidecar).
2. **`resolver-cli`** — thin binary, JSON stdin → JSON stdout, typed error
   documents. Exit 0 when an output document was produced (including
   `not_implemented` and `infeasible`), 2 when the input was rejected, 1
   on I/O failure.
3. **Adapters (later, only if the owner says it works)** — Python sidecar
   caller + validity guard + fallback; Swift/UniFFI bindings.

Supporting pieces:

- `schema/resolver-input.schema.json`, `schema/resolver-output.schema.json`
  — hand-written JSON Schemas mirroring the Rust types (a core test checks
  required fields and candidate facts stay in sync).
- `fixtures/` — synthetic session input + the P0 output stub. Invented
  data only; real history is never committed.
- `../tools/export_resolver_input.py` — Python exporter that resolves a
  real input document for a date/session type from the database and config
  (read-only). Its output contains real history-derived facts: keep it
  local, never commit it.

## Input / output documents

Everything resolved, nothing to interpret. Schema-versioned
(`schema_version: 1`); an unknown version is rejected with a typed
`unsupported_schema_version` error, never guessed. Unknown fields are
rejected too.

Input: session (date, type), slots (id, role main/secondary/accessory/
power, essential, scheme sets/reps/RIR/rest, permitted patterns, previous
exercise), choose-one groups, and per-slot candidate pools in catalogue
order. Each candidate carries its facts: exercise id, pattern, family,
volume group, primary muscles, spinal cost, selection tax, demands, dwell
count, last-choice date, suitability (can/will/feels-bad, or null when
unrated), veto/injury status, disabled-pattern flag, e1RM basis if known,
load increment/equipment. Pools are raw — ineligible candidates stay in,
with the facts that exclude them, so the core owns eligibility and can
report every exclusion.

Constraints: required patterns, weekly spinal cap + already-spent, volume
targets/band + already-done per group, time target, top-set intent.
Settings: dwell target/weighting (+ optional seed), node budget,
role-quality criterion order, eligibility flags, injury-preference weights
when active, warm-up ramp, time-estimate constants.

Output: `resolved` (assignment per slot with sets/reps/RIR/load, warm-up
ramp, top-set/back-offs; volume ledger; time estimate; diagnostics;
warnings), `infeasible` (typed constraint + slot), or — P0 only —
`not_implemented` with empty diagnostics.

## Phases

- **P0 (this):** input/output schema (Rust types + JSON schema), Python
  exporter, synthetic fixtures, Rust CI job. `resolve()` validates the
  schema version and returns typed `not_implemented`.
- **P1:** eligibility + dwell + search + evaluator (selection; loads
  supplied/stubbed), property tests.
- **P2:** loads, top-set/back-offs, warm-ups, volume ledger, time.
- **P3:** corpus harness vs the Python resolver: validity + divergence
  categories (not identity), sample sessions for owner judgement.
- **P4 (only on owner approval):** shadow integration behind a flag,
  Python validity guard, fallback.

Each phase is a PR to `development`.

## Usage

```sh
# Export a real input document (read-only; keep the output local)
python tools/export_resolver_input.py --db /path/to/coach.db \
    --date 2027-01-04 --session-type squat --out /tmp/resolver-input.json

# Run the CLI over it (P0: prints the not_implemented document)
cargo run --manifest-path rust/Cargo.toml -p resolver-cli \
    < /tmp/resolver-input.json

# Or over the synthetic fixture
cargo run --manifest-path rust/Cargo.toml -p resolver-cli \
    < rust/fixtures/session-input.json

# Tests and lints (also the CI lane)
cargo test --manifest-path rust/Cargo.toml
cargo clippy --manifest-path rust/Cargo.toml --all-targets -- -D warnings
```

`--seed N` on the exporter pins `settings.dwell.seed`; omit it for a free
draw. `--node-budget N` overrides the placeholder search budget.

## Known P0 stubs / open modelling questions

- `equipment` is always null: the taxonomy carries no equipment field.
- `settings.node_budget` has no Python counterpart (the beam has width/cap/
  evaluation budgets instead); the exporter defaults it to a placeholder
  (200,000).
- Candidate `spinal_cost` is the base cost of one exposure. The Python
  weekly rule scales cost by exposure sets; `constraints.spinal.spent` is
  that rule's authoritative output. How the Rust search charges a proposed
  session against the cap is a P1 decision.
- Readiness, deload, minimum-session shaping and top-set blockers are not
  exported in P0: the document describes a normal template session. The
  exporter fails loudly when no session-time target is recorded rather
  than inventing one.
- Suggestion-only/unrated preview filtering is adapter work: unrated
  candidates are exported with `suitability: null` and the eligibility
  settings say what that means.

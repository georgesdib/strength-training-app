# Rust resolver experiment (issue #80)

An implementation of the resolver principles in Rust, judged by
sanity and principle-conformance. Eventually intended for on-device
(iPhone) and server use; for now it is standalone and judged by the owner
("it works when I say it works"). Production behaviour changes only
behind the `rust_resolver.enabled` flag (below), which is on by default.

  **Status: P3 implemented and owner-judged ("it works", 2026-12-26);
first real-corpus run on odroid-1 complete (2026-12-26, below); exporter optimisation done; flagged Rust prescriber implemented
(issue #80 next step 2), default off; issue #96 moves programme
shaping and load reduction into the core in stacked PRs (DUP +
under-MEV, then deload + injury ceiling/per-lift, then back-flare +
exposure/MRV/spinal trims + load-stack cap).** Selection
(eligibility, dwell, exhaustive search, evaluator/role-quality
hierarchy, typed infeasibility) plus clean modifiers, load solving,
top-set/back-offs, warm-ups, volume ledger and time estimate (P2),
programme shaping (DUP final scheme and the under-MEV added set,
issue #96), load reduction (injury ceiling, per-lift step and
deload trigger/scope derivation and arithmetic from raw facts, issue #98 PR 5), back-flare
effort hold/erector dose, exposure/MRV/spinal trims and the
automatic load-stack cap (issue #96 PR B), and
the corpus harness (which retains an offline independent validity tester). Loads
are computed **once, for the winning assignment only** — never inside
search evaluation (benchmark constraint). Unknown e1RM is a null load
  plus `needs_load_basis`, never invented. Schema version is **29**
  (issue #153: core-owned final spinal week in the output diagnostics;
  v26 optional exact load catalogue, issue #137; v25 output adapter
  facts and VBT targets; v24 explicit accessory-only minimum shape;
  v23, issue #98 PR 5: raw deload schedule/ledger rows and resolved policy
  with core-owned scheduled/reactive/local trigger and scope derivation;
  issue #98 PR 1: raw policy/calendar facts with core-owned hinge-day,
  block-week, DUP cycle/scheme, competition/top-set, exposure and
  continuity derivation; v17 top-set safety override via
  `top_set_lift_ineligible` and removal of the dead
  `top_set_safety_override`/`equipment` fields; v15
  accessory-only rescue + typed load facts for broader forced shapes;
  v14 continuity calibration typed fact; PR #107 removed the under-MEV per-item ceilings and made the main-lift top-up permission
  shared; v12 added scaled spinal accounting; issue #96 typed RIR broke v10 clean-slate: absolute RIR
targets/floors/caps/windows are typed working RIR 0..=5 and
warm-up rungs state `rir: "warm_up"`; the stored RIR 6 sentinel
(DEC-RIR-01/05) exists only downstream at the storage boundary.
Earlier breaks, each clean-slate with no shims: v10 typed policy
facts, v9 technique/minimum/time-fit facts, v8 back-flare/trim/
load-stack facts, v7 deload + injury-ceiling/per-lift facts,
v6 DUP + under-MEV facts, v5 role-quality settings supplied
instead of compiled, and the issue #88 removal of invented
readiness/deload/taper core modifiers — readiness is retired
(DEC-READINESS-25) and taper is structure-only; see the stage
  ownership table below). The P3 harness has now run on the owner's real history on odroid-1
  (first result 2026-12-26, below; the report is shared, never committed).

Canonical reference for the principles:
`docs/technical/methodology/RESOLVER-ALGORITHM.md`. Tracking issue: #80. Mechanism as implemented and stage ownership:
`docs/technical/methodology/RUST-RESOLVER-AS-IMPLEMENTED.md`. Plain-language Rust vs Python comparison:
`docs/technical/methodology/RUST-VS-PYTHON-RESOLVER.md`.

## Why this exists

The Python resolver remains the flag-off fallback; with the flag on, the Rust core is the training-decision authority and the adapter no longer re-derives its facts per request. This experiment asks a
different question: if the same principles were implemented from scratch in
Rust — typed quality key, exhaustive-first search, diagnostics as
first-class output, typed infeasibility — would the result be easier to
reason about, faster, and portable enough to run on-device as well as on
the server? Validity under the principles is the goal; the P3
corpus harness supplies sessions for the owner's judgement.

This is a narrower revival than `docs/plans/RUST-RESOLVER-PORT.md`, which
planned a full prescription-build sidecar (validity-gated, Python
adapter, shadow rollout) and was deferred on 2026-12-18 with no work
package active. That plan ported the whole build reachable from
`build_from_inputs`; this experiment is the resolver's pure decision core —
selection, loads, volume and (schema v18, issue #98) raw-fact derivation —
reimplemented from principles, free to differ. The deferred plan's rollout ideas were not retained: no shadow
mode and no Python fallback — a Rust failure fails the prescribe. An offline
independent validity checker is retained for tests/tools, not as a
request-path gate (owner decision, 2026-12-30).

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

- **Dwell.** One mechanism for one job: a seeded weighted draw
  within pattern class, weight
  `exploration_floor + (1 - exp(-count/tau))`, last choice folded into the weighting
  (weight × `1 - probability`), recorded in diagnostics. Seeded in
  tests, free otherwise — and the seed actually used is always reported,
  so any ordering can be reproduced by pinning it. Cap semantics carry
  over: candidates at/above `settings.dwell.target` rotate out, unless
  every eligible candidate is at the cap, in which case the pool is
  kept whole with a `dwell_all_at_cap` warning.
- **Role quality.** The hierarchy is hard-coded as types — a typed quality
  key with derived `Ord` (`evaluator::QualityKey`, field order *is* the
  hierarchy) — so adding a criterion in the wrong place is a visible type
  change. Role priority, criterion order, thresholds and
  ordinal class values are supplied in `settings.role_quality`
  (exported from `resolver-role-quality.v1.yaml`); unknown
  criterion names are skipped with a limitation, never guessed.
- **Search.** Exhaustive DFS over complete assignments, units assigned
  most-constrained-first, with spinal / required-pattern / lexicographic
  prefix pruning (below). A node budget (`settings.node_budget`) is the
  safety valve: when it binds, the best-so-far is returned with
  `budget_bound` in diagnostics and a `search_budget_bound` warning.
  Beam search only as a bounded fallback if exhaustive proves intractable.

### Drop / demote

- **The old additive score fallback** in the quality key. If every
  principled component ties, rank cost + the seeded assignment key
  (canonical order only after an exact hash tie) is the honest
  tie-break; catalogue order never decides.
- **Suggestion-only candidates.** The core sees only assignable
  candidates; preview filtering is adapter work. The exporter still
  exports raw pools (unrated candidates have no rating row in the
  safety block, plus the eligibility settings), but eligibility excludes suggestion-only
  candidates with a named reason, so an automatic assignment never
  contains one.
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
- **Property tests as spec**: never chooses outside the pool, hard
  constraints never violated, choose-one exactly-one, missing-data
  neutrality, seeded-mode reproducibility, infeasibility only for
  essential/required structure (`resolver-core/tests/properties.rs`).

## Architecture

Three layers, one dependency direction:

1. **`resolver-core`** — pure, no I/O, no clock, no filesystem, no
   database. The adapter supplies raw dated facts and resolved YAML; the
   core's `prepare` pass derives the core-owned policy facts (schemas v18-v23,
   issue #98 PRs 1-5; schema v22 supplies the host dwell counters and adds
   PR 4's volume-history derivations, schema v23 adds PR 5's deload
   trigger/scope derivation) before selection, and one call returns one output
   document (`resolve` = prepare + selection; `resolve::resolve_document`
   expects prepared input). Modules: `prepare`, `history`, `volume_history`, `deload`, `dates`, `eligibility`,
   `dwell`, `search`, `evaluator`, `role_quality`, `loads`, `modifiers`,
   `top_set`, `volume`, `warmup`, `session_fit`, `programme` (DUP final
   scheme + under-MEV obligation, issue #96), `catalogue` (exact load table, schema v26), `resolve` (pipeline), plus
   `input`/`output` document types. Eventually intended to compile
   unchanged for on-device (static lib / XCFramework) and server (sidecar).
   Dependencies: `serde` / `serde_json` only (`proptest` is dev-only);
   `serde_json` keeps key order because documents declare UI order.
2. **`resolver-cli`** — thin binary, one-shot modes: full session
   document, `--config-only` (raw configuration documents and saved
   settings in, resolved settings, feature policies, exercises and
   session templates or every error out; issue #172),
   `--vbt-only` (VBT calibration), `--deload-only`
   (read-only deload facts; below), `--context-only` (read-only
   programme and active-injury context; below), `--volume-only`
   (read-only volume/under-MEV/exposure facts; below), `--spinal-only`
   and `--continuity-only` (read-only weekly spinal cost/cap and
   continuity calibration; below), each JSON on stdin -> one JSON
   document on stdout with typed error documents and documented exit
   codes below.
3. **Python adapter (flagged prescriber)** —
   `strength_coach/prescribe/rust_prescriber.py`: export → CLI
   subprocess → conversion to the existing prescription format. The core
   returns the candidate facts conversion needs and the full VBT target
   calibration. Swift/UniFFI bindings remain later work.

Supporting pieces:

- `schema/resolver-input.schema.json`,
  `schema/resolver-output.schema.json`,
  `schema/vbt-input.schema.json` — hand-written JSON Schemas
  describing the Rust types. A core test checks required top-level fields,
  candidate facts and output statuses stay in sync; schemas document the
  contract for non-Rust consumers, Rust types are the authority.
- `fixtures/` — synthetic session input (seed pinned), the recorded
  resolved output for it, and the narrow VBT calibration input derived
  from that fixture's history. Invented data only; real history is never
  committed.
- `../strength_coach/prescribe/rust_export.py` — Python exporter that
  resolves a real input document from database and config (read-only);
  `../tools/export_resolver_input.py` is its CLI wrapper. Its output
  contains real history-derived facts: keep local, never commit.
- `../tools/rust_corpus.py` — P3 corpus harness (below): last 36 actual
  sessions, Rust vs Python re-run as-of, divergence report. Read-only.
- `../strength_coach/prescribe/rust_validity.py` — offline independent
  validity checker: output vs input document only, imports nothing else
  from `strength_coach`, rules restated from this README. The corpus
  harness and targeted tests run it; `../tools/rust_validity.py`
  re-exports it. It is not on the request path.

The core never reads YAML, SQLite or the clock: documents, saved
settings rows and the date arrive in the input — the seam a phone
adapter would need as much as the server. It owns what configuration
means: `--config-only` applies the defaults, the saved row in force and
the local overlay, and runs every check. `strength_coach/core_config.py`
is the only Python caller and keeps the answers in memory; Python has
no second version of these rules.

Exercises come out as one table with every fact the documents state
about an exercise; session templates and collections refer to it by id.
That part (`catalogue`) depends on the documents only, never on a saved
setting, and reports its errors separately (`catalogue_errors`), so a
bad setting cannot stop the host from recognising a logged exercise.

## Algorithm (selection core + P2 loads + programme shaping)

Pipeline: eligibility → dwell → exhaustive search → evaluator.
The evaluator prices every complete assignment with its under-MEV
added sets already applied (effective sets feed the volume band,
volume error, role-quality volume classes, injury load and time
estimate), and the winner's loads/top-set/warm-ups solve at the final
DUP reps. `resolve()` either returns a valid assignment with
diagnostics, or a typed infeasibility; it never quietly improvises a
fallback.

### Eligibility (`eligibility.rs`)

Hard pass/fail before everything, first matching reason recorded, in
stable order (slot template order, then canonical exercise id):
pattern disabled → pattern not permitted (including unclassified) →
constraint veto → injury exclusion → suitability. Suitability:
unrated is assignable only when `require_can_do` is off (deliberate
opt-in, neutral class); when it is on, unrated is suggestion-only
(`confirm`) or excluded (`exclude`) — either way not assignable here.
A rated `can_do=false` always excludes. `will_do=false` /
`feels_bad=true` never assign; the block flags only decide whether
the adapter shows them as suggestions, and the exclusion detail says
which. Suggestion-only candidates therefore never reach search.

### Dwell (`dwell.rs`)

Cap first: at/above `settings.dwell.target` rotates out
(`dwell_cap` exclusion); if every eligible candidate is at cap the
pool is kept whole, `all_at_cap` set, `dwell_all_at_cap` warning.
Then one weighted draw **within pattern class** — structural classes
with a known-history candidate first, then pattern name; within a class
known-history candidates precede never-done ones (bounded-budget
feasibility guard); dwell never moves a candidate across a class and
input pool order never decides.
Weight is `exploration_floor + f(count)` (supplied from
`resolver.dwell.exploration_floor` YAML) with the bounded factor
`f(c) = 1 - exp(-c/tau)` (exploration floor keeps zero-dwell lifts
reachable; incumbents are sticky). The slot's last choice (most
recent `last_choice_date` among eligible, canonical-smallest id on a
date tie, else the previous choice when in pool) is folded into the
weighting: weight × `(1 - probability)`, retained as fallback, never
removed. Sampling is Efraimidis–Spirakis (`u^(1/weight)` keys, higher
first) with candidate-stable `u` keyed only by (session seed, slot id,
exercise id) — FNV-1a framing + SplitMix64 finaliser, stated in
`dwell.rs`; adding/removing a member never reshuffles survivors.
Weights, keys, last-choice flag and rank are all in diagnostics. Rank
(0-based dwell position) feeds rank cost; exact final ties use the
seeded assignment key.

### Search (`search.rs`)

Exhaustive DFS over complete assignments. A *unit* is a slot or a
choose-one group (exactly one alternative emitted, with its own
scheme/pool; coverage and volume count only the chosen one). Units
assign **most-constrained-first** (fewest dwell-ordered options, ties
by template order — structural session shape, not candidate order);
the order is recorded as `diagnostics.search_order` (groups named by
group id). Options try in dwell-rank order (choose-one rank ties by known
history, then the seeded candidate draw keyed by group and exercise,
then canonical ids), so the first complete assignment is already a strong
best-so-far. Seeded ordering also decides which best-so-far a binding
node budget returns.

Pruning, all sound (never removes the winner):

- **Spinal:** running scaled total (distinct exercises, set/intensity bands)
  plus `spent` must stay within cap. A candidate with unknown spinal
  cost is pruned — feasibility cannot be proved for it, and unknown
  is never read as zero.
- **Required-pattern feasibility:** required patterns must remain
  matchable to distinct units (assigned covering units plus
  unassigned units with a covering option), checked by bipartite
  matching.
- **Lexicographic bounding:** if even the optimistic band/top-set
  prefix (band reachable given remaining units' managed-set ranges;
  top-set not certainly penalised) ranks below the best-so-far's
  prefix, prune — later components cannot overcome a prefix deficit.
  When the optimistic prefix only ties the best-so-far, an optimistic
  role-class vector is compared too: exact classes where already
  determined (assigned main criteria; secondary complementarity once
  the main lift is assigned; per-criterion maxima over an unassigned
  main unit's options), scale maxima elsewhere, ignoring interactions
  (coverage, redundancy, volume) that can only lower actual classes.
  Component-wise optimism is lexicographically at least any
  completion, so pruning below the best-so-far is sound; the bound is
  skipped when a unit could emit more than one role. Leaves compare
  by an allocation-light key core; the winner is re-evaluated in full
  for its breakdown. Measured on synthetic empty-history exporter
  documents (62–92 candidates, 7–10 units): exhaustive search is
  0.11M–6.57M nodes, so even the 250,000 default budget binds on three of
  four session types (release ~0.3–0.5 s to the budget), but the
  dwell-ordered best-so-far matched the exhaustive winner in all
  four. The role bound pruned nothing there — no history means every
  main candidate shares the neutral classes; with real history it
  bites earlier; the P3 real corpus set the 250,000 default (below).

Node budget: one node is one DFS visit (root included);
`settings.node_budget` caps visits. When it binds, search stops,
`budget_bound=true`, `exhaustive=false`, and the best-so-far is
returned with a warning — or typed `search_budget_exhausted`
infeasibility when no complete assignment was reached. Prune counts
(`pruned_spinal`, `pruned_required_pattern`, `pruned_bound`) are in
diagnostics.

**Hot-path implementation (2026-12-30).** DFS order, node-budget
accounting and best-so-far pruning remain sequential: the budget cutoff
depends on visit order, so parallel branch evaluation would change
budget-bound results. The leaf keys of the last unit's options are pure,
so that frontier is evaluated in parallel through Rayon and folded back
in option order; node counts, leaf counts, budget decisions and output
documents are unchanged. The leaf key skips the spinal and
required-pattern feasibility checks the DFS has already proved, reuses
precomputed required-pattern coverage and matching buffers, and reuses
the role-priority order; role-class values are pushed into their vectors
without per-slot temporaries and the seeded tie hash never formats
intermediate `slot=exercise` strings. The under-MEV plan is not built
when no group is under target. On the ODROID host (4 cores), two
budget-bound real sessions with the same input for baseline and final
binaries fell from **8.14 s to 2.91 s** (250,000 nodes, 149,853 leaves;
median of three alternating runs) and from **9.84 s to 3.02 s** (242,254
leaves; median of three); the output documents were byte-identical in
both. The leaf-parallel stage alone took the already-optimized binary
from 3.94 s to 2.91 s and from 4.88 s to 3.02 s.

Those are Rust search timings only. The full web/iOS prescription still
pays Python export, rule evaluation and finalisation; the independent
validity derivation and VBT target calibration are no longer per-request
Python work, one build shares a single clean-set read across its history,
context, exposure and minimum-shape consumers, the exporter derives its
history rows from that loaded frame, parsed collections are reused for the
build, and plain canonical JSON is encoded directly with a byte-identical
result. On the owner's live data (2026-12-30, cold previews, median of
three fresh processes), the accessory preview fell from 16.7s to 7.0s and
the hinge from 22.5s to 10.5s with this build. The VBT status page fell
from 7.3s to 1.1s (median of three fresh-process runs): it now sends the
narrow VBT input and uses a lightweight set count instead of building the
full document and loading a RuleContext.

Empty pools: a non-main slot/group with no eligible candidate is
omitted with a warning (`slot_skipped_no_eligible_candidate` /
`choose_one_group_skipped_no_eligible_candidate`) — essential flag
or not, never a voluntary skip when options exist. This is the
injury-modified-session principle (DEC-RESOLVER-38): the athlete
keeps the main lift and every safe slot. Required-pattern coverage is
eligibility-aware: a required pattern is relaxed when the surviving
eligible units cannot match every requirement to distinct units —
because its covering slot was omitted, no eligible candidate in a
surviving slot covers it, or one choose-one unit is the only cover
for two requirements. The relaxed patterns are listed in
`omitted_required_patterns` and warned
(`required_patterns_relaxed_omitted_slots` when only omitted slots
could cover them, `required_patterns_relaxed_unavailable` otherwise).
A pattern no slot's candidates can structurally cover is never
relaxed; it remains `required_pattern_uncovered`. Typed infeasibility
is reserved for the main lift: main slot empty (`no_eligible_candidate`),
main choose-one group empty (`choose_one_unsatisfiable`), structurally
uncoverable required pattern (`required_pattern_uncovered`), spinal
cap (`spinal_cap`), or budget exhaustion with no assignment.

### Evaluator and role quality (`evaluator.rs`, `role_quality.rs`)

Hard feasibility first: scaled spinal cap and required-pattern
coverage by distinct slots (pool containment, eligibility and
choose-one structure hold by search construction). Then the typed
lexicographic key, greater is better, field order is the hierarchy
(`RESOLVER-ALGORITHM.md` §6):

1. **Band gate:** post-session total over constrained groups inside
   `[band_low, band_high]` beats outside, unconditionally. Sets with
   no volume-target key or no constrained group count towards no
   group. No computable band (no groups / no positive target) reads
   inside with a `volume_band_not_computable` limitation.
2. **Top-set intent:** only a *required* intent left unsatisfied (on
   the core-derived `top_set_would_apply` fact for the chosen main
   candidate) ranks below neutral/satisfied. Preferred fallback is
   not penalised. Unknown fact / no main is neutral
   with a limitation, never a violation or a satisfaction claim.
   Breakdown `top_set_intent_satisfied` is `null` when intent is off,
   there is no main, or the fact is unknown.
3. **Role classes**, main → secondary → accessory (power excluded),
   slots in template order, criteria in configured order, classes
   exactly per §6.1 (see below).
4. **Volume closeness:** symmetric error, sum of per-group
   `|after - target|` over sum of targets; `null` when not
   computable.
5. **Recovery/practicality:** time over target (estimate =
   `Σ sets×(set_seconds+rest)/60 + warmup_estimate_minutes`; no
   target reads 0 with a limitation), then active-region injury
   load, then assignment warning count. Injury load is the highest
   per-region weighted demand over working sets counting only
   exercises linked to that region (`injury_regions`), unknown
   demand at the neutral level value; `null` when off / no active
   region / uncomputable. Assignment warnings are
   `unrated_selected` and `unknown_load_basis`; global warnings
   (all-at-cap, skipped, budget) are constant across
   assignments and not counted.
6. **Rank cost** (sum of each candidate's dwell rank), then the **seeded assignment
   tie key** (hash of seed + canonical assignment signature, smaller
   wins), then **canonical stable order** (sorted `slot=exercise`
   pairs, smaller wins) after an exact hash tie.

No additive score anywhere; float components are quantised to
integer micro-units inside the key so `Ord` is total and exact, with
unquantised values in the breakdown. Missing data is neutral plus a
named limitation (`code:slot_id` in `diagnostics.limitations` and
`quality_key.limitations`), never optimistic.

Role classes (§6.1; class values and thresholds supplied from
`resolver-role-quality.v1.yaml`):

- **Main specificity:** same lift 3, same pattern 1, another
  permitted pattern 0; unknown previous choice
  neutral 2. **Exposure:** intensity ≥ 0.80 with `ok` e1RM quality
  aged ≤ 14d is 2, partial (age ≤ 45d) 1, missing 1, below band 0.
  **Suitability:** explicit positive 3, unrated 2, caution 1.
- **Secondary complementarity** vs the main lift actually selected:
  same pattern / volume-target key 1, different
  pattern 3, missing taxonomy 2. **Volume usefulness:** deficit
  filled within 15% tolerance 3, already at target 1, filled past
  tolerance 2, missing 2. **Redundancy** vs main + other selected
  non-power work: duplicate pattern/key (or same exercise) 1,
  shared primary muscle 2, complementary 3, missing 2.
- **Accessory coverage:** pattern/volume-target key already supplied by other
  selected work 1, uncovered 3, missing 2 (own slot excluded,
  symmetric across accessories). **Productive volume:** same deficit
  rule as volume usefulness. **Stimulus-to-fatigue:** supplied
  stimulus rating (1–3) × highest mandatory tax axis (accessory:
  axial+skill; essential: axial+systemic+skill) through the §6.1
  matrix (high/low 4 … low/high 0, incomparable trade-offs share a
  class); missing either input neutral 2 with
  `stimulus_to_fatigue_missing_rating`.

### Spinal arithmetic (PRG-SPINE-001 scaled unit, issue #105)

Scaled sum: candidate `spinal_cost` is the base cost of one
exposure; each **distinct** chosen exercise contributes base x
set-count band factor (sets aggregated across slots choosing it)
x intensity band factor (highest planned intensity among those
slots: supplied exposure intensity, else Epley ratio at final
reps/RIR). `constraints.spinal.spent` is this week's scaled cost
from the rule's own function over performed work, and
`constraints.spinal.set_factors`/`intensity_factors` carry the
YAML band policy (`PRG-SPINE-001.params`, web-UI
`spinal.override`; required, fail-fast). Five heavy sets cost
more than one light set; the cap is the established weekly cap
in the same unit.
`spinal_cost: 0.0` means known not to count
(not high-fatigue-spinal or excluded pattern); `null` means it
counts but the base cost is unknown, and
such a candidate is pruned.

## Input document reference

Schema version 29 (`schema_version: 29`). Unknown versions are rejected with
a typed error, never guessed. Unknown fields are rejected everywhere
(`deny_unknown_fields`): a field the core does not understand is a schema
mismatch, not something to silently ignore.

The adapter supplies raw dated facts and resolved YAML/config. The core's
`prepare` pass derives the hinge day, block week, DUP plan and per-slot
scheme, competition window/top-set RIR, top-set eligibility, exposure
inputs and continuity anchor (schema v18, issue #98 PR 1), and the safety
facts — injury/flare/back-flare state, suitability, constraint vetoes,
pattern disablement, injury exclusion/regions, the per-lift injury
ceiling and the per-candidate back-flare treatment — from the raw
`safety` rows and resolved policy (schema v19, issue #98 PR 2), and the
training-history facts — last-used, e1RM basis/decay, load
facts/progression evidence, per-lift components (including the VBT
calibration median) and continuity calibration — from the bounded raw
`history` rows and resolved policy (schema v21, issue #98 PR 3), before
selection; the dwell counter is supplied by the adapter from the mutable
host state, raw and without modulo (schema v22); the
volume/exposure/spinal history facts — weekly ledger done/target/band,
under-MEV judgements with injury-blocked groups, exposure signal/groups/
abstentions, MRV prior sets and spinal week/prior cost/mix/spent — come
from `history.continuity_sets` plus the raw `volume` rows and resolved
policy (schema v22, issue #98 PR 4); and the deload trigger/scope —
due scheduled occurrence, acceptance overlay, deferral presentability,
spinal/local reactive triggers and presentation composition — from the
raw schedule/ledger rows, symptom attribution rows and resolved policy
(schema v23, issue #98 PR 5); those derived fields are internal and
not on the wire. The derivation moves are tracked field by
field in
[docs/technical/reference/RUST-INPUT-OWNERSHIP.md](../docs/technical/reference/RUST-INPUT-OWNERSHIP.md);
the cross-repository host-adapter contract is
[RESOLVER-DECISION-OWNERSHIP.md](https://github.com/georgesdib/strength-app/blob/development/docs/plans/RESOLVER-DECISION-OWNERSHIP.md).

The independent `load_ceiling.excluded_regions` wire field is removed: the
core skips `safety.flare_policy.back_region` when deriving the per-lift
injury ceiling, because the back-flare stage owns that region's response.

### Top level

| Field | Type | Semantics |
|---|---|---|
| `schema_version` | integer | Must be `29`. Checked before the rest of the document is decoded. |
| `session` | object | Which session is being resolved. |
| `calendar` | object | Raw calendar facts: block anchor, last session, block-window session/measured-override dates, active break intervals, competition date and the long-break threshold. The core derives the block week and competition window from these (schema v18, issue #98 PR 1). |
| `slots` | array | Slots in template order. |
| `choose_one_groups` | array (required, schema v10) | Alternative slot groups; exactly one per group emitted. |
| `constraints` | object | Hard constraints and targets for this session/week. |
| `modifiers` | object | Empty object (schema v21): the flare reading is core-derived from `safety` symptom rows (schema v19) and the continuity calibration from `history` rows (schema v21). Readiness is retired; taper is structure-only. |
| `history` | object | Bounded raw training-history rows + resolved policy (schema v21, issue #98 PR 3; dwell counters supplied at schema v22): per-candidate `candidate_days` (last-used date)/`dwell_counts` (host mutable counter, raw)/`equivalents`, the `e1rm_applicable` taxonomy projection, `e1rm_sets`/`load_sets`/`lift_sets`/`vbt_sets`/`continuity_sets` row lists (each bounded to its derivation; VBT and continuity read full relevant history), candidate `overrides`/`withdrawals`, and `e1rm_policy`/`progression_policy`/`lift_policy`/`vbt_policy`/`continuity_policy`. Extraction resolves record identity only (voided/superseded excluded, effective velocity resolved); the core derives last-used, basis/decay, load facts, per-lift components and both calibrations, and consumes the supplied dwell counter as-is. Rows stay in memory; snapshots store the document hash/diagnostics, not rows. `e1rm_policy.max_reliable_reps`/`max_usable_reps` are the YAML rep caps (thresholds `load.e1rm_max_*_reps`, profile-resolved, web-UI editable; reliable must not exceed usable). Each row's `flags` is a list of stored flag names typed in the core as `SetFlag` (`REPS_TYPO` is `SetFlag::RepsTypo`, defined host-side once as `ingest.clean.FLAG_REPS_TYPO`; unknown names are preserved and not judged). `vbt_policy.fit_rir_low/high` are working-RIR integers (0..=5; above the scale is malformed at decode). |
| `volume` | object | Raw volume-history rows + resolved policy (schema v22, issue #98 PR 4): declared-break rows (union-window intersection plus cancellation closure), applied-deload dates, current-week exemptions, the taxonomy `exercise_projection` for every exercise (display label, pattern, configured volume-target key, primary muscles, true taxonomy flags, high-fatigue-spinal gate, taxonomy spinal base cost), and `policy` (profile-resolved volume policy incl. landmarks in policy order, budget targets in ledger order — the ordered `weekly_target` rows are the ledger keys, and the landmarks are the managed subset, every landmark required to be a ledger key — with profile-resolved set accounting, exposure thresholds, spinal costs/excluded patterns). No key list is duplicated in the document; both Python and the core derive the ledger and managed sets. Set rows are not repeated; derivations read `history.continuity_sets`. A projection key of null with a non-null pattern states an unregistered pattern, rejected only when a derivation needs the key. |
| `deload` | object | Raw deload facts + resolved policy (schema v23, issue #98 PR 5): `config` prescription arithmetic, `policy` (master/scheduled/reactive/local enablement, `every_weeks`, consecutive weeks/flares, local scope/lookback/`scope_confidences` — profile-resolved, fail-fast, no code defaults), and `schedule` (presentation `none`/`issuance`/`preview`/`forecast`/`cli_confirmed`/`cli_unconfirmed`, issuance id, pending owner-decision overlay, bounded break/postponement/decision ledger rows: breaks covering/shifting with cancellation closure, postponements/decisions at or before the session date). The core derives trigger/scope and the arithmetic; acceptance/deferral/issuance ledger writes and all copy stay adapter-side. No supplied applied/suggestion decision. |
| `undulation` | object | Raw DUP policy (schema v18, issue #98 PR 1): enabled, cycle weeks, per-cycle-week layer plans, named schemes (reps + exclusions), main-only schemes, fallback scheme names, maximal-hinge scheme/allowlist/warning patterns. The core derives the block week, cycle week, session plan and per-slot scheme/fallback/exclusion/override/warning facts; `null` is not on the wire. |
| `under_mev` | object | Multi-week landmark policy (issue #96): `enabled`, `add_sets`, `allow_main_top_up`. Per-group rows (`group`, `mev`, `average_sets`, `weeks`, `status`, `blocked_region`) are core-derived (schema v22) over the configured window with declared-break reset weeks; groups with no observed sets in the window are absent and carry no obligation. |
| `safety` | object | Raw safety rows + resolved safety policy (schema v19, issue #98 PR 2; attribution/deload fields schema v23): bounded `symptom_rows` (entry-age window plus latest dated/known-as-of carry-in per region, unioned with the local-deload lookback through the next morning; each row carries attribution session/exercise/confidence), latest `suitability_rows` per pool candidate, `constraint_rows` matching the pool plus supersession-chain closure, `injury_regions` link policy with label/`deload_enabled`/`attribution_scope_enabled`/`min_session_load`, `load_weights` (YAML exposure weights), `load_ceiling` values, `flare_policy` (back region, mild/full boundary, erector dose), `suitability_defaults`, and the `patterns` registry projection. The core derives every safety fact and the local deload trigger; the ceiling skips the back region; the document stays in memory and snapshots store its hash/diagnostics, not the rows. |
| `trims` | object | Trim policy (schema v8, issue #96 PR B): `exposure` (opt-in + YAML guardrails), `mrv` (enabled + per-group MRV in landmark policy order), `spinal` (cap + YAML band factors). Signal/ratio/abstain/groups, prior-7-day sets and spinal week/prior cost/`prior_mix` are core-derived from the raw volume history (schema v22); the spinal cap/factors must state the same policy as `constraints.spinal`. |
| `session_fit` | object | Technique/minimum/time-fit facts (schema v9, issue #96 PR C; accessory rescue schema v15): `technique` (requested, include-main, named patterns or null = main scope, note pattern shape, YAML multiplier/RIR floor/cap from `technique-throttle.v1.yaml`), `minimum` (requested, target, include-main), `time_fit` (enabled, required target; disabled only for forced substitution/addition), `accessory_fallback_enabled` (true for generation, false in forced prune), `config` (all `minimum-session.v1.yaml` values; no separate accessory-fallback length — rescue target is requested minimum/smallest YAML minimum target capped by time fit), `protect_top_set`, `e1rm_window_days`. The exporter always parses both YAML documents fail-fast, requested or not; no code default remains for those keys on either path. |
| `settings` | object | Dwell, search budget, criteria order, eligibility, injury preference, modifiers, competition window policy, load adjustment, warm-up, time. |
| `catalogue` | object, optional | Exact load catalogue request (schema v26, issue #137): all-taxonomy static candidate facts (`exercises[]`, the pool candidate shape), all-exercise `equivalents`/`e1rm_applicable`, `overrides`/`withdrawals` effective on or before the session, latest `suitability_rows` per exercise, `constraint_rows` matching any taxonomy exercise/pattern with supersession closure, and the registry `quality_stop` wording. Present only on iOS issuance; web/preview/what-if documents carry no `catalogue` key. Decoded and validated independently of the plan document: a malformed subdocument omits the catalogue with a typed `load_catalogue_error` and never fails a resolved plan. Working-set history is not duplicated — derivation reuses `history.continuity_sets` and the plan's VBT calibration. |

### `session`

| Field | Type | Semantics |
|---|---|---|
| `date` | string `YYYY-MM-DD` | Session date; a document label, core does not read the clock. |
| `session_type` | string | E.g. `squat`, `hinge`, `bench_squat`, `bench_hinge`. A label; the core never parses session-type vocabulary. |
| `hinge_day_by_type` | object (type → bool) | YAML-authoritative hinge-day flag per session type (schema v18, issue #98 PR 1). The core derives `session.hinge_day` from this mapping for PRG-SCHED-001. |

### `slots[]`

| Field | Type | Semantics |
|---|---|---|
| `id` | string | Slot id, unique within the session (e.g. `squat_main`). |
| `role` | enum | `main` \| `secondary` \| `accessory` \| `power`. Drives role-quality criteria. Power = intent/quality, not a load target. |
| `essential` | bool | Non-negotiable session structure: empty eligible pool is typed infeasibility (non-essential skips with warning); also gates warm-ups via `settings.warmup.apply_to_essential` (P2) and mandatory tax axes. |
| `scheme` | object | Template prescription for whoever fills the slot. Belongs to the slot alternative, not the exercise. Final reps may differ under core-derived DUP; sets change via under-MEV addition and deload reduction. |
| `allow_top_set` | bool | Whether this slot may take top-set structure and main-candidate exposure inputs; false for forced amendment slots. The core still owns the top-set eligibility decision (schema v18). |
| `flare_override` | enum \| null | Raw template flare override (`hold_effort` \| `erector_dose`), or `null` for the derived back-flare treatment (schema v19). |
| `permitted_patterns` | array of string | Patterns allowed to fill this slot. Hard eligibility (`pattern_not_permitted`). |
| `previous_choice` | object \| null | Exercise actually performed in this slot last completed session of same type, with taxonomy facts (`exercise_id`, `pattern`, `volume_target_key`, `primary_muscles`) so specificity needs no taxonomy lookup. `null` neutral (class 2). |
| `candidates` | array | Finite explicit pool; array order carries no ranking (ordering is the seeded dwell rule). **Raw:** ineligible candidates stay in with excluding facts, so core owns eligibility and diagnostics name every exclusion. Nothing outside may be chosen. |

The core derives per-slot DUP facts (layer, scheme/fallback reps, exclusions,
overrides, warnings and per-scheme top RIRs) from `undulation` and
`calendar`; they are internal, not on the wire (issue #98 PR 1).

### `slots[].scheme`

| Field | Type | Semantics |
|---|---|---|
| `sets` | integer | Working sets. |
| `reps_low` / `reps_high` | integer | Rep range; seconds for time-based candidates. |
| `rir_low` / `rir_high` | working RIR (integer 0..=5) \| null | RIR target range (schema v11 typed RIR); `null` for power/quality-stop. A value above 5 is malformed at decode: a warm-up is never a scheme target (DEC-RIR-01). |
| `rest_seconds` | integer \| null | Rest between sets; feeds time estimate. |
| `load_source` | enum | `e1rm` \| `double_progression` \| `bodyweight`. |
| `power` | bool | Power scheme: intent/quality, not load target. |
| `quality_stop` | string \| null | Stop rule for power work instead of RIR, when configured. |

### `slots[].candidates[]`

`null` always means unknown, never a default. Core-derived candidate
facts (exposure inputs, top-set eligibility, continuity anchor, the
safety facts: suitability, veto, injury exclusion/regions, pattern
disablement, injury ceiling, back-flare treatment, and the history
facts: last-used, e1RM basis/decay, load fact, per-lift
components) are prepared internally from raw facts and are not on the
wire (schema v21, issue #98); the dwell counter is supplied on the wire
from the host's mutable state (schema v22).

| Field | Type | Semantics |
|---|---|---|
| `exercise_id` | string | Canonical id; history keys off it. |
| `pattern` | string \| null | Fine taxonomy pattern; `null` unclassified, eligibility decides. |
| `volume_target_key` | string \| null | Materialised volume-target key: weekly ledger group its sets count towards and required-pattern coverage key. `null` (no pattern) counts towards no group. |
| `primary_muscles` | array of string | Feeds complementarity/redundancy. |
| `main_lift` / `primary_compound` | bool | Taxonomy flags. |
| `loadable` | bool | External load can be prescribed. |
| `time_based` | bool | Scheme reps are seconds. |
| `spinal_cost` | number \| null | Base cost, scaled in selection (above). `0.0` = known not to count; `null` = counts but unknown, never zero — pruned by search. |
| `selection_tax` | object \| null | `axial`/`systemic`/`skill`/`rom`, 1–3. `null` unrated, never assumed cheap; no less-taxing claim either way. |
| `demands` | map → enum | Per dimension (`axial_spinal`, `trunk_stability`, `technical`, `local_muscular`, …): `unknown`\|`low`\|`moderate`\|`high`. Dimension-specific claims, not a fatigue score, not comparable across dimensions. |
| `taxonomy_flags` | array of string | Taxonomy boolean properties that hold, sorted (schema v19); injury link clauses and the back-flare scope match on these names. |
| `load_increment_kg` | number \| null | Rounding increment, if loadable/known. |
| `stimulus_rating` | integer 1–3 \| null | Provisional ordinal stimulus derived by exporter from `local_muscular` demand + compound flags. `null` unrated, neutral. |
| `bodyweight` | bool | Taxonomy bodyweight type; judges erector-dose basis match. |
| `direct_erector` | bool | Taxonomy direct-erector flag (schema v9); minimum gate hinge-day check. |
| `rir_window` | object \| null | PRG-RIR-001 window `{min, max}` for this exercise (schema v9), or null. |
| `rounding_increment_kg` | number | Executable-load rounding increment for every candidate (schema v9), technique scaling + minimum gate. |

### `choose_one_groups[]`

`id` (unique) and `slot_ids` (alternatives in template order). Exactly one
alternative emitted with its own scheme/essential/pool; coverage and
volume count only the chosen one. A slot belongs to at most one group.

### `constraints`

| Field | Semantics |
|---|---|
| `required_patterns` | Materialised volume-target keys that must be covered by distinct slots (raw pattern also covers). Hard; never silently dropped. |
| `spinal.cap` / `spinal.set_factors` / `spinal.intensity_factors` | Weekly spinal cap (hard veto) and YAML set/intensity band factors (issue #105). Scaled cost already spent is core-derived from the raw volume history (schema v22), not supplied. |
| `volume.groups[]` | Managed ledger groups in policy order (`group` only). Target/done sets this week are core-derived (schema v22); fractional sets are real. |
| `volume.band_low/high_total_sets` | Core-derived total weekly band the session should land inside; band gate is first lexicographic component. Not supplied. |
| `volume.tolerance` / `band_min_sets` | Band tolerance fraction (e.g. 0.10); minimum per-group half-width in sets. |
| `time_target_minutes` | Planned target or `null`. Soft: over-target is a quality component, not feasibility. |
| `top_set.intent` | `off`\|`preferred`\|`required`. Required-unsatisfied ranks below applied. |
| `top_set.backoff_percent` | Back-off load fraction of top set, e.g. 0.85. |
| `top_set.fallback_above_rir` | Ceiling for top-set RIR. |
| `top_set.max_absorbed_rir_bump` | Largest injury/per-lift RIR bump a top set absorbs (DEC-RESOLVER-14 policy from `resolver.top_set.max_absorbed_rir_bump` YAML, required, no code default); a larger bump withholds structure. |
| `top_set.rir_by_scheme` / `top_set.default_rir` | Per-scheme top-set RIR policy and the default when no named scheme applies (schema v18, issue #98 PR 1). The core derives the competition window and final-scheme top RIR, withholds structure when the configured RIR is above `fallback_above_rir`, and turns a taper into the top-set blocker. |
| `safety.symptom_rows[]` | Raw symptom rows `{log_id, region, logged_on, recorded_on, timing, level}`. Known-as-of derivations (injury state, modifier flare) require both dates on/before the session date; the dated back-flare state reads `logged_on` alone. Severity is derived in the core from the supplied `flare_policy` boundary (DEC-SYMPTOM-08). |
| `safety.suitability_rows[]` | Latest rating per pool candidate `{exercise_id, rated_on, can_do, will_do, feels_bad}`; absent flags take `suitability_defaults`, no row is unrated. |
| `safety.constraint_rows[]` | Raw constraint records incl. supersession/tombstones; declared dates govern, only `hard_exclude` vetoes, lowest constraint id records the reason. A cannot-do rating is its own `cannot_do` reason, never a veto. |
| `safety.injury_regions[]` / `load_ceiling` / `flare_policy` / `patterns` | Resolved YAML policy: per-region signal/entry-age/link clauses (direct/indirect/irritants), ceiling values, back region + severity boundary + erector dose, pattern enablement/power. The generic ceiling skips the back region. Missing/malformed policy is invalid input, never a default. A candidate pattern absent from `patterns` is disabled (fail closed). |
| `history.continuity_sets[]` / `history.continuity_policy` | Every working set at or before the session plus the calibration gates (enabled/apply, minima, ratio bounds, max gap, bootstrap draws/seed, confidence, max CI width, factor floor, allow-relax). The core fits completed returns per gap band (SplitMix64 bootstrap seeded from YAML) and derives the typed band status/factor; the fixed medium/long multipliers come from `settings.modifiers`. |

### `settings`

| Field | Semantics |
|---|---|
| `dwell.target` | Cap: at/above rotate out unless all are. |
| `dwell.tau` / `dwell.probability` / `dwell.exploration_floor` | Bounded-factor scale / last-choice fold probability / draw weight floor (`resolver.dwell.exploration_floor` YAML, distinct from probability). |
| `dwell.seed` | Optional seed pinning draw for tests; absent = free draw, seed used reported in diagnostics. Reproducibility not required. |
| `node_budget` | Search safety valve (DFS visits, root included); reports `budget_bound`. Exporter default 250,000 from the profile setting `rust_resolver.node_budget` (web UI Settings → Resolver → Rust resolver; see P3 corpus result below). |
| `role_quality.*` | Role priority, criterion order per role, exposure heavy band + e1RM age thresholds, suitability classes, per-criterion class scales (specificity/complementarity/volume/redundancy/coverage/productive-volume/stimulus-to-fatigue, each with neutral missing value; volume scales carry tolerance, other scales stamp `tolerance: null` — typed absence, no 0.0 filler, schema v10), mandatory tax axes. Exported from `resolver-role-quality.v1.yaml`; core compiles in no class value. |
| `eligibility.require_can_do` | Governs unrated only: on = unrated not assignable, off = unrated assignable. Rated `can_do=false` always excludes. |
| `eligibility.unrated_mode` | `confirm` (suggestion-only) or `exclude`. |
| `eligibility.will_do_blocks` / `feels_bad_blocks` | Whether those ratings are suggestion-only (true) or hidden (false) adapter-side; neither is assignable here. |
| `injury_preference.*` | Soft regional penalty, never filter/feasibility: `enabled`, `level_values` (level→risk), `region_weights` (region→dimension→weight). Active regions are core-derived from `safety` (schema v19). Weights only when enabled. |
| `modifiers.*` | Core modifier constants: flare multiplier/RIR floors, continuity short/medium/long gap thresholds, medium/long multipliers (short fixed factor is the identity — RIR-only by definition), RIR bump/anchor excess, combined-factor `min_factor`/`max_factor` (`max_factor` 1.0: no core modifier raises a load), and `automatic_load_stack_floor` (YAML load-stack guard, #96 PR B). No readiness/taper constants. |
| `competition.*` | Competition-window policy (override enabled, peak weeks, taper days), supplied (schema v18, issue #98 PR 1). The core derives none/peak/taper from the raw calendar competition date and these settings. |
| `load_adjustment.*` | Injury-ceiling factor bands + RIR cap, per-lift weights/trigger threshold/corroborating components and the per-lift component policy (`lift_rir_reference`, `lift_e1rm_tolerance`, `lift_velocity_tolerance`, `lift_prior_window_days`), exported from `thresholds.v1.yaml` `load_adjustment` (fail-fast: a missing YAML key fails the export, never a code default). |
| `warmup.*` | `enabled`, `percents` ramp fractions, `reps` per rung, `bar_kg`, `bar_reps`, `apply_to_essential`. |
| `time.set_seconds` / `warmup_estimate_minutes` | Time-estimate constants. |

## Output document reference

Tagged by `status`: `resolved` or `infeasible`. (The P0
`not_implemented` variant was removed in P1.)

### `status: "resolved"`

| Field | Semantics |
|---|---|
| `schema_version` | Output version, currently `29`. |
| `load_catalogue` / `load_catalogue_error` | Exact load catalogue (schema v26, issue #137), resolved output only: `load_catalogue` is the `load-catalogue/v2` table (grid reps 1-20 x RIR 0-5; per exercise availability + typed refusal reason, essential/accessory load + effective-RIR cells — scalar broadcast or row-major table, accessory omitted when identical to essential — set cap/delta, erector dose, VBT targets by rep count) when the request asked for one and derivation succeeded, else null. `load_catalogue_error` is the typed best-effort failure (`catalogue_request_invalid`/`catalogue_derivation_failed`) beside a resolved plan, else null. Cells state exactly what the forced-substitution path prescribes (DUP/under-MEV/deload/per-lift/injury-ceiling/trims/technique/minimum/time-fit/top-set never apply to a forced pick, so they never apply to a cell; back-flare hold/dose, continuity and the load-stack floor do). |
| `adapter` | Core-derived adapter facts (schema v25). `candidates[]` carries each slot candidate's `slot_id`, `exercise_id`, `suitability`, `vetoed`, `pattern_disabled`, `injury_excluded`, `e1rm_basis` and `load_fact` for conversion. `vbt` carries the core's VBT target calibration: `window_days`, `full` and optional `recent` frames (`targets`, `excluded`, `params`, `notes`). Python conversion and target stamping use these; they do not re-derive them. |
| `assignment[]` | Per emitted slot, template order: `slot_id`, `exercise_id`, final `sets` (template + under-MEV + accessory fill/cap when rescued, deload/dose reduction, exposure/MRV trims, minimum/time-fit cuts; spinal/minimum/time-removed slots absent) and final `reps_low/high` (DUP scheme reps), `dup_scheme_name` (null for power/no plan), `under_mev_added_sets`, `accessory_fill_sets`, `accessory_capped_sets`, `load_reduction` (ceiling, factor, RIR bump, lift adjustment/trigger, deload applied/ratio, `supplied_load_ratio` for supplied-base load facts (core modifiers folded in; technique ratio recorded separately), `technique_ratio`/`technique_factor`, `continuity_band`/`continuity_factor`/`continuity_calibrated`, rationale refs incl. `MOD-GAP-001`/`MOD-TECH-001`/`MOD-MIN-001`/`MOD-TIME-001`), `rir_low/high`, `load_kg` solved at final reps-low and final effective RIR (null + `load_unknown_reason` + `needs_load_basis` when unknown), `adjusted_e1rm_kg` (post-reduction), `effective_rir` (working RIR 0..=5 or null; raises saturate at 5), `modifier_reasons[]`, `warmups[]` (each rung `{load_kg, reps, rir: "warm_up"}`, schema v11), `top_set` (main slot; status/reason/groups at final reps/RIR/sets), `flare_state`, typed `dose` ceiling (bodyweight \| added-kg \| null, schema v10), `load_stack_capped`. |
| `omitted_required_patterns[]` | Structural list of required patterns relaxed because the surviving eligible units cannot cover them (empty when none): omitted slots, no eligible covering candidate in a surviving slot, or a distinct-unit conflict. Consumers must read this field, never parse the warnings. The validity checker excuses an uncovered occurrence only when the kept requirements stay matchable to distinct eligible units and the listed occurrence could not be added back. |
| `volume_ledger[]` | Per constrained group: target, done-before, session, after, per-group band low/high (`max(band_min, tolerance×target)` half-width), `position` (`under`\|`within`\|`over`). Final prescribed sets (template + under-MEV − deload/dose − trims, spinal removals absent); the quality key's volume remains selection-time, pre-reduction, so a deliberate deload does not fight the band that chose the session. Ledger rows exist only for constrained volume groups. |
| `time_estimate_minutes` | Final sets/rest + warm-up allowance estimate. |
| `diagnostics` / `warnings[]` | Below. Warnings: `code`, `message`, optional `slot_id` — structured first, prose second. Codes include `needs_load_basis`, `dwell_all_at_cap`, `slot_skipped_no_eligible_candidate`, `choose_one_group_skipped_no_eligible_candidate`, `search_budget_bound`, `unrated_selected`, `unknown_load_basis`, plus the programme warnings `dup_week`, maximal-hinge, `under_mev_applied` (`MOD-VOL-002: …`), under-MEV injury (`MOD-INJURY-001: …`) and the load-reduction warnings `load_adjustment`, `back_flare` (deload copy is adapter-composed from the structured outcome, schema v23 — the core emits no deload warning) (`MOD-BACK-001: …`), `continuity` (`MOD-GAP-001: …`), `load_stack_cap`, trim warnings `exposure_trim`/`volume_cap_over_mrv`/`volume_cap`/`spinal_trim` and session-fit warnings `technique_throttle`/`minimum_session`/`time_fit`/`top_set_resize` and `accessory_only_fallback`, documented message shapes (exposure take is the configured take). Diagnostics carry the always-present `continuity` outcome (band rows + amended items; infeasible: bands echo, no items), the always-present `accessory_only` outcome (`applied`, `status`, main/omitted essential slots, effective target, before/after minutes, added/capped sets, filled rows; infeasible states whether rescue was attempted), and `technique`/`minimum`/`time_fit` outcomes (null when unrequested/disabled; infeasible always null), including `removed_slots` the checker reconstructs the pre-fit winner from. Programme/load-reduction warnings do not count in the quality-key warning count, so they cannot steer selection. |

### `status: "infeasible"`

No valid assignment under hard constraints. `infeasibility`:
`constraint`, optional `slot_id`, `detail`; plus diagnostics/warnings.
Constraint values P1 emits: `no_eligible_candidate` (essential slot),
`choose_one_unsatisfiable` (essential group),
`required_pattern_uncovered`, `spinal_cap`,
`search_budget_exhausted`. (`volume_band`, `time_target`,
`top_set_intent` remain in the enum for later phases; in P1 those are
soft hierarchy components, never infeasibility.) Successful output
(CLI exit 0), not an error: caller decides fallback.

### Snapshot metadata (issue #88)

The persisted generated-session snapshot and the resolver metadata
carry the same `candidate_pools`: the **eligible dwell-ordered pools**
from `diagnostics.dwell_ordering`, not the raw input pools. Slots
with no ordered pool are omitted from the map; a non-chosen
choose-one alternative with eligible candidates is included (it is an
alternative, not an omission). Preview rank/alternatives derive only
from these ordered eligible pools.

`omitted_slots` lists every omitted slot — not assigned and no
eligible ordered pool — including each empty choose-one alternative.
Excluded counts use the documented omission vocabulary
(`pattern_disabled`, `pattern_not_permitted`, `constraint_veto`,
`active_injury`, `unrated_pending_confirmation`/`unrated_excluded`,
`cannot_do`, `will_do_preference`, `feels_bad_preference`);
`dwell_cap` and eligible candidates are never counted. Cause/reason
follow the documented omission rules: the injury-modified label
appears only when an injury-excluded candidate would otherwise have
been eligible. Structural `omitted_required_patterns` is carried in
the resolver metadata, and in the `injury_modified`/`modified_session`
note when a slot was omitted.

The snapshot `rust` block persists full diagnostics
(`exclusions`, `dwell_ordering`, `search_order`, `search`,
`limitations`, `quality_key`, `undulation`, `under_mev`, `deload`,
`deload_suggestion`, `deload_evaluation`, `load_adjustment`, `back_flare`, `load_stack`,
`trims`) plus per-slot
assignment details
(`modifier_reasons`, `load_unknown_reason`, `adjusted_e1rm_kg`,
`effective_rir`, final `sets`/`reps_low`/`reps_high`,
`dup_scheme_name`, `under_mev_added_sets`, `accessory_fill_sets`, `accessory_capped_sets`, `load_reduction`,
`flare_state`, typed `dose` ceiling (bodyweight \| added-kg \| null, schema v10), `load_stack_capped`),
alongside seed/source,
schema version, CLI name,
volume ledger, time estimate and warnings. Snapshot slot specs carry
the final DUP reps and final sets, not the template scheme. The
input document itself is not persisted; only its hash travels.

### Diagnostics

| Field | Semantics |
|---|---|
| `exclusions[]` | Every excluded candidate: slot, exercise, `reason`, optional detail, canonical exercise-id order within slot. Reasons: `pattern_not_permitted`, `pattern_disabled`, `constraint_veto`, `injury_excluded`, `cannot_do`, `will_do`, `feels_bad`, `unrated`, `dwell_cap`. |
| `dwell_ordering[]` | Per slot: `entries[]` in dwell order (`exercise_id`, `pattern`, `dwell_count`, `weight`, `draw_key`, `last_choice`, `rank`), `seed_used` (base seed actually used, pinned or free), `all_at_cap`. |
| `search` | `nodes_visited`, `assignments_evaluated` (complete assignments reaching the evaluator), `node_budget`, `budget_bound`, `exhaustive`, `pruned_spinal`, `pruned_required_pattern`, `pruned_bound`. |
| `search_order` | Unit ids in assignment order, most-constrained-first; groups by group id. Empty when search never ran (essential empty pool). |
| `quality_key` | Lexicographic comparison component-by-component in hierarchy order — no composite score, this *is* the comparison: `band_inside`, `top_set_intent_satisfied` (null off/no-main/unknown), `role_classes[]` (criterion classes in configured order, higher better, missing = neutral), `volume_error` (null not computable), `time_over_target_minutes`, `injury_load` (0–1, null off/no active region), `warning_count` (assignment warnings only), `rank_cost`, plus `spinal_total`, `volume_total_after_sets`, `time_estimate_minutes`, `stable_order` (sorted canonical pairs; the seeded tie key is recomputable from `seed_used` and this signature), `limitations`. Null unless resolved. |
| `limitations[]` | Missing-data limitations for the winning assignment, `code:slot_id` (e.g. `exposure_missing:main`, `stimulus_to_fatigue_missing_rating:acc`). |
| `undulation` | DUP outcome or `null`: `cycle_week`, ordered `plan`, and `applied[]` per emitted non-power slot (`slot_id`, `exercise_id`, `layer`, final `scheme_name`, final reps, `fallback_used`). Conversion rebuilds the `undulation` plan note and `undulation_week` from this; no Python undulation reducer runs flag-on. |
| `under_mev` | Under-MEV outcome: `applied`, `changes[]` (`group:exercise+sets`), `exercise_ids[]`, `injury_blocked[]` (`{key, region}` — documented note shape), and `blocked[]` (`{group, reason, region}`) documenting every unmet obligation. Reasons: `injury`, `no_eligible_accessory`, `time_target`. An obligation is never silently dropped. |
| `deload` | Structured applied-deload outcome (trigger, block week, scope/scope source, attribution, regions, patterns, exercise ids, typed evidence, policy, event/window/owner fields + config + `items_changed_sets`/`items_changed_loads`/`rir_capped`), or `null`. No human copy; the adapter composes the note/warning. |
| `deload_suggestion` | Structured suggestion-only outcome (trigger, block week, `applied: false`, typed scheduled evidence, event/window/owner fields), or `null`. No set, load or RIR changed; suggestion copy is adapter-composed. |
| `deload_evaluation` | Structured trigger evaluation, always present (including infeasible): reactive `status` (`disabled`/`not_evaluated`/`activated`/`not_activated`/`failed`), `trigger`, structured `failures[]`, and the `spinal`/`local`/`scheduled` halves. A failed reactive evaluation is a non-blocking diagnostic, never a silent negative. |
| `load_adjustment` | Injury/per-lift outcome: `applied`, `injury_ceiling_applied`, `lift_reduced[]` (stepped-down exercises, template order), `per_lift` note rows for the chosen items. |
| `back_flare` | Back-flare outcome or `null`: `held`/`reviewed_unchanged`/`dose` ids, pre-trim. |
| `load_stack` | YAML `floor` + `capped` ids, pre-trim. |
| `trims` | Trim outcome or `null` (infeasible): exposure/mrv/spinal documented note shapes; spinal carries `removed_slots` for checker reconstruction. |
| `spinal_week` | Final weekly spinal exposure of the emitted session (schema v27, issue #153) or `null` (infeasible): ISO `week`, scaled `cost` including the session's final sets (prior work plus one exposure per distinct counting exercise, set/intensity band factors at planned Epley intensity — the same derivation the spinal trim and minimum gate judge), effective `cap`, and the exposure `mix`. Conversion requires it on a resolved output; the host renders its descriptive `spinal_cap` block and `SPINAL_CAP` validation issue from these facts and never re-derives the week. The fact describes the prescribed session: nothing lowers sets after conversion flag-on (issue #155). |

### Error document

Input rejection, emitted by CLI shell / returned by `run_json`:

```json
{"status":"error","error":{"code":"unsupported_schema_version","found":99,"supported":[29]}}
{"status":"error","error":{"code":"invalid_input","message":"..."}}
```

- `unsupported_schema_version`: version present but unsupported (including
  non-integer `"1"`). Checked before body decode. Rejected, never guessed.
- `invalid_input`: bad JSON, missing version, missing/mistyped/unknown
  fields.

Infeasibility is not an error and never uses this shape.

## Session choice (`--schedule-only`)

The session type selects the template, so it is chosen before the resolver input is
exported (issue #157 B2/B3). The input is `{schema_version, date,
recent_session_types, pool_aware, session_types, safety, eligibility, dwell,
fallback}`: the planned type of each training day up to the date, and for each of the
four identities its slots, choose-one groups, required patterns and candidates with
only the facts eligibility reads. The output is `{schema_version, session_type,
reasons, target_minutes}`.

The core keeps a six-session target of two squat, two hinge and two bench sessions,
over the families that are currently available. `pool_aware` (`resolver.enabled`)
availability needs every slot and required pattern to be fillable; otherwise only a
constraint or a cannot-do rating on a default main lift blocks. If nothing is
available, any family with an eligible main lift may still be chosen. If there is
none, `session_type` is `accessory`, with the reasons and the fill target (the
smallest configured minimum target, capped by the athlete's maximum).

A bench pick that cannot be trained gives way to the other bench identity. The
programme forecast keeps the host scheduler; `tests/test_rust_schedule.py` compares the
two. A core failure refuses the build.

## Edited-item warm-ups (`--plan-only`)

An amendment changes loads after resolution. The input is
`{schema_version, warmup, items: [{essential, load_increment_kg, load_kg, group_loads}]}`
and the output `{schema_version, warmups}`, one ramp per item in order, built by the
same rule as a resolved session from the heaviest group load. Ramps depend on no safety
fact, so none is sent. Items are read, never changed.

## Schema versioning policy

- One integer `schema_version` for input and output; currently `30`.
  Schema v30: top-level `accessory_shape` (`slot_patterns[{slot_id, pattern}]`,
  `history[{date, pattern}]`), present exactly when
  `session_fit.minimum.accessories_only` is set, and output
  `diagnostics.accessory_shape`. `slots` is then the whole accessory pool. Before
  search the core ranks the slots (non-power first, then least recently trained
  pattern over `pattern_history_days`, never trained first, then template order),
  keeps each slot that still fits the target at its planned sets, caps kept slots
  at `accessory_max_sets`, and refuses the input if none fits. After selection
  and under-MEV additions the winner gets the accessory fill (as the rescue:
  cap, then round-robin accessory-role non-power slots within the volume, MRV and
  spinal caps) toward the target. The outcome is `target_minutes`,
  `before_minutes` (whole pool), `after_minutes` (kept slots after cap and fill,
  before reductions), `retained_slot_ids`, `omitted_slot_ids`,
  `added_sets` (fill) and `removed_sets` (pool sets less kept capped sets and
  fill, not below zero).
  Schema v29: optional `slots[].group_shape`, the set groups (sets, rep range, RIR,
  no load) of a plan item being swapped, on the forced slot only. The core solves a
  load per group from the same reduced facts as the slot, at the group's reps and at
  its RIR plus what the modifiers added to the slot's, and returns them in the
  existing `top_set` block with status `applied`. The block is absent (straight sets)
  when the final set count differs from the shape or a load is unknown. The heaviest
  group drives the warm-ups. Flag-on finalisation no longer resizes groups in Python:
  the core's session-fit resize is the only one.
  Schema v28: optional `deload.frozen_decision`, the decision an issued plan was
  prescribed under (its `diagnostics.deload` without the run counts). The adapter
  sends it only for a swap or addition to that plan, with `deload.schedule.presentation:
  none`; any other presentation is invalid input. It reduces load only, because the
  changed item's sets and RIR already include the deload or are the athlete's own.
  The offline catalogue applies the build's decision the same way, per cell and scope.
  Schema v27: output `diagnostics.spinal_week` — the core's final
  weekly spinal exposure for the emitted session (week, scaled cost
  at final sets, cap, exposure mix), so flag-on finalisation and
  validation render the descriptive spinal block and `SPINAL_CAP`
  issue from core facts and no Python weekly-spinal derivation runs
  on a flag-on prescription build (issue #153); no input-field
  change beyond the version. The flag-on rule evaluation likewise
  excludes the Python `weekly_spinal_cap` predicate (the other
  verdicts the adapter consumes still evaluate), so the policy
  outcome no longer counts a Python spinal verdict.
  Schema v26: optional `catalogue` request subdocument and resolved-output
  `load_catalogue`/`load_catalogue_error` — the exact load catalogue
  (`load-catalogue/v2`) derived in the same call for iOS issuance,
  best effort (issue #137, owner option B).
  Schema v25: output `adapter` facts (conversion candidate facts and
  the full VBT target calibration); no input-field change beyond the
  version. The independent validity checker is offline test tooling,
  not a request-path gate.
  Schema v24: the explicit accessory-only minimum shape.
  Schema v23: raw deload schedule/ledger rows and the full resolved
  trigger policy for core-owned scheduled/reactive/local trigger and
  scope derivation (issue #98 PR 5; clean-slate, no shim): supplied
  `deload.applied`/`deload.suggestion` are removed, symptom rows carry
  attribution, injury regions carry deload/attribution-scope policy,
  exposure load weights are YAML policy, and the output carries
  structured deload/suggestion outcomes plus `deload_evaluation` with
  no core copy.
  Schema v22: the adapter supplies the current mutable dwell counter
  (`history.dwell_counts`, raw, no modulo) from `exercise_dwell_state`;
  last-used stays history-derived; and raw volume-history rows/policy
  (`volume` block; set rows read from `history.continuity_sets`) for
  core-owned weekly ledger done/target/band, under-MEV judgements with
  injury-blocked groups, exposure signal/groups/abstentions, MRV prior
  sets and spinal week/prior cost/mix/spent (issue #98 PR 4; clean-slate,
  no shim).
  Schema v21: bounded raw history rows/policy for core-owned
  dwell/last-used, e1RM basis/decay (rep caps supplied in
  `e1rm_policy` from thresholds YAML), load facts/progression,
  per-lift components and continuity/VBT calibration; set flags
  are a typed name list (`SetFlag`, unknown names preserved) and
  the VBT fit RIR band is `WorkingRir`-typed (issue #98 PR 3;
  clean-slate, no shim).
  Schema v20: candidate/previous-choice `lift_group_family` removed;
  role-quality grouping is the volume-target key (issue #113 stage 2).
  Schema v19: raw safety rows + resolved safety policy for core-owned
  injury/flare/back-flare state, eligibility/veto/suitability/injury
  facts, per-lift injury ceiling and back-flare treatment (issue #98
  PR 2; clean-slate, no shim). Forced substitution has no adapter
  pre-validation: the core's typed exclusion is the refusal reason.
  Schema v18: raw policy/calendar facts for core-owned hinge-day, block-week,
  DUP cycle/scheme, competition/top-set, exposure and continuity derivation
  (issue #98 PR 1; clean-slate, no shim).
  Schema v17: coarse candidate/previous-choice `family` removed; pattern
  families were retired in favour of collections (Python-side config).
  Schema v16: candidate `top_set_safety_override` replaced by
  `top_set_lift_ineligible`, dead `equipment` field removed, and the
  injury-preference safety override derived after the final fit
  (clean-slate, no shim).
  Schema v15: accessory-only rescue (`session_fit.accessory_fallback_enabled`,
  assignment
  `accessory_fill_sets`/`accessory_capped_sets`, diagnostics
  `accessory_only`) and typed candidate `load_fact` replacing the
  supplied-load sign class (clean-slate, no shim).
  Schema v14: continuity calibration — `modifiers.continuity_calibration`
  typed fact, `settings.modifiers.continuity_short_gap_days`,
  assignment `load_reduction.continuity_band/factor/calibrated`,
  diagnostics `continuity` outcome (clean-slate, no shim).
  Issue #96 PR C bumped 8 → 9: `session_fit` facts, candidate
  supplied-load sign class/`direct_erector`/`rir_window`/
  `rounding_increment_kg`, spinal `prior_mix`, assignment
  `technique_ratio`/`technique_factor`, diagnostics
  technique/minimum/time-fit outcomes (clean-slate, no shim).
  Issue #96 PR B bumped 7 → 8: `back_flare`/`trims` facts,
  candidate `back_flare_policy`/`bodyweight`/`decay_factor`,
  `settings.modifiers.automatic_load_stack_floor`, assignment
  `flare_state`/`dose`/`load_stack_capped`, diagnostics
  back-flare/load-stack/trim outcomes (clean-slate, no shim).
  Issue #96 PR A bumped 6 → 7: candidate `load_adjustment` facts,
  `deload` decision/suggestion/config, `settings.load_adjustment`,
  assignment `load_reduction`, diagnostics deload/suggestion/
  load-adjustment outcomes, top-set deload blocker derived from the
  decision fact (clean-slate, no shim). Issue #96 first PR bumped
  5 → 6: `undulation` + per-slot `dup` +
  `under_mev` input facts, nullable `top_rir`, assignment
  `dup_scheme_name`/`under_mev_added_sets` with final sets/reps, and
  diagnostics `undulation`/`under_mev` outcomes (clean-slate, no
  shim). Issue #88 bumped 4 → 5: `settings.role_quality_criteria` replaced by
  `settings.role_quality` (role priority, thresholds, class scales,
  mandatory tax axes exported from config). Issue #88 also bumped 3 → 4: readiness/deload/taper/adjustment modifier
  inputs, constants and blockers removed clean-slate (readiness
  retired; taper structure-only), `max_factor` 1.0.
  P2 bumped 2 → 3: modifier inputs/constants, continuity anchors,
  top-set blockers/top RIR, warm-up-set seconds, load output fields.
  P1 bumped 1 → 2: required-field adds/renames (`previous_choice`,
  `volume_target_key`, candidate P1 facts, diagnostics entries) and
  removal of `not_implemented` are breaking, and v1 documents are
  rejected, not shimmed.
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

Resolves facts through the production paths: template/policy/catalogue/registry/roles/permitted patterns/raw
pools from `prescribe.generator`; dwell/last-used/previous choices via
`StoreView`; raw safety rows (bounded symptom/suitability/constraint
records) and resolved safety policy in the `safety` block (schema v19);
candidate/previous-choice facts (materialised volume-target key from the
configured pattern mapping, primary muscles, stimulus rating) from production
taxonomy/role-quality/policy paths; spinal cap/band factors from feature
settings; the raw `volume` rows/policy (schema v22, issue #98 PR 4) for
core-derived ledger/under-MEV/exposure/MRV/spinal history. Issue #98 PR 1 exports raw facts/policy instead
of resolving them: `calendar`, the raw DUP policy (`undulation`),
`session.hinge_day_by_type`, `slots[].allow_top_set`,
`settings.competition` and the top-set RIR map; the core derives the
hinge day, block week, DUP plan/scheme, competition window/top-set RIR,
top-set eligibility, exposure and continuity. Issue #98 PR 2 exports
the raw `safety` rows/policy and slot `flare_override`/candidate
`taxonomy_flags`; the core derives the safety facts. A missing DUP/scheme
policy key or unknown scheme still fails the export — fail-fast, no code
default. Private `generator` helpers are
reused deliberately; public boundary is possible follow-up refactor.

```sh
python tools/export_resolver_input.py --db /path/to/coach.db \
    --date 2027-01-04 --session-type squat --out /tmp/resolver-input.json
```

Options: `--db`, `--date`, `--session-type
{squat,hinge,bench_squat,bench_hinge}` (required); `--seed N` pins dwell
seed; `--node-budget N`; `--out PATH` (default stdout).

**Spinal units:** scaled set/intensity unit (above), the
established PRG-SPINE-001 weekly unit.

**Privacy:** real-DB output contains real history-derived facts. Local
file only, never commit. Fixtures synthetic. Fails loudly if no
session-time target recorded rather than inventing one.

### Exporter performance (issue #80, next step 1)

The P3 corpus made the exporter the bottleneck on odroid-1 (export
median ~10.9 s vs Rust resolve ~2.9 s, Python prescribe ~23.6 s;
target export+resolve < 5 s). Profiling a scaled synthetic database
(375 sessions, ~20k sets, warm in-process `build_document`, median of
5 per session type) found, per export: `_e1rm_bases` ~65% — of which
gathering *every* derived input (full clean-set history, exposure
report, injury signal, settings state, training days) only to read
the e1RM override/withdrawal rows, and `select_load_base` copying
and date-parsing the whole history frame for each of ~90 candidates;
`RuleContext` loading/enriching the whole history ~26%; five
full-history `clean_sets` frame builds in total. Config/taxonomy/
demand YAML was already stamp-cached in-process; the resolver-policy
YAML was not (injected-document parse bypassed its content cache).

Optimisations, all behaviour-preserving (output byte-identical for
the same inputs, verified by SHA-256 over all four session types on
both the scaled synthetic database and the owner's real database,
aggregate timings only):

- e1RM overrides/withdrawals read directly via named `StoreView`
  reads; no derived-inputs gather.
- History frame bounded to `min(week start, date - e1RM window)`:
  the load-base selector discards older sets, spinal spent needs
  only the current week, enrichment is per-row, and dated state
  (gap days) comes from its own queries.
- Sets/overrides/withdrawals grouped by exercise once; the selector
  receives only the candidate's history-equivalent rows, in frame
  order. History-equivalents are a single-pass index instead of
  per-candidate scans.
- Fully-injected resolver-policy parses cached by a digest of every
  input document (policy, taxonomy, templates, catalogue, patterns):
  any edit changes the digest and re-parses, validation errors are
  not cached, partial injection stays uncached. Config/taxonomy/
  demand documents keep their existing mtime+size stamp caches.
  Nothing history-derived is cached across exports, so a new
  session, rating or override is visible on the next export in a
  long-lived server process (tested).

Measured (this machine, warm in-process, median across session
types): synthetic 375-session export 1.57 s → 0.22 s (~7.2x); real
database 0.87 s → 0.12 s (~7.1x); cold CLI on the real database
2.16 s → 1.30 s (interpreter import + first config parse now
dominates). Projected odroid-1 export at the same ratio:
~10.9 / 7.1 ≈ 1.5 s, so export+resolve ≈ 1.5 + 2.9 ≈ 4.4 s —
inside the < 5 s target, assuming the odroid ratio tracks this
machine's; the owner's next corpus run is the check. Remaining
warm cost is mostly the weekly volume panel (~25 ms here), injury
signal and per-candidate selector calls on the bounded frame.

## CLI

```sh
cargo run --manifest-path rust/Cargo.toml -p resolver-cli \
    < rust/fixtures/session-input.json
```

One JSON document stdin → one JSON document stdout: real selection
plus P2 loads/structure and programme shaping. Human diagnostics to stderr; stdout always
machine-readable. `--vbt-only` takes the narrow VBT input
(`schema/vbt-input.schema.json`: session date plus VBT rows and the
e1RM/VBT policies) and prints `{"schema_version": 28, "vbt": ...}`
(the calibration-only document). `--deload-only` takes the narrow
deload document and prints the structured deload facts (read-only, no
selection search). `--context-only` takes the narrow programme/injury
context document and prints the core-derived context facts (read-only, no
selection search). `--volume-only` takes the narrow read-only volume-history
document and prints the core-derived weekly volume, under-MEV and exposure
facts (read-only, no selection search). `--spinal-only` takes the narrow
weekly spinal-cost document and prints the core-derived week cost, cap,
contributions and unknown-cost exercises (read-only, no selection search).
`--continuity-only` takes the narrow continuity document and prints the
core-derived calibration bands (read-only, no selection search). Without any
option the CLI resolves the full session input as before.

| Exit | Meaning | Stdout |
|---|---|---|
| 0 | Output produced, incl. `infeasible` (typed outcome, not an error). | Output document |
| 2 | Input rejected. | Error document |
| 1 | I/O failure (stdin/stdout/serialisation). | Nothing guaranteed; stderr message |

## Read-only deload (issue #126 item 1)

Read-only surfaces that report standing deload state do not build a
prescription document. The exporter builds a **narrow deload-only
document** (`rust_export.build_deload_document`): only the raw rows and
resolved policy the core's deload derivation reads — date and block
anchor, the `deload` config/policy/schedule block, symptom rows for
deload-enabled regions (local lookback window through the next morning,
plus the latest carry-in per region), injury-region deload policy and
load weights, relevance-bounded working sets, the e1RM-applicable
projection and usable-reps cap, the taxonomy projection for
high-fatigue/region-linked/performed exercises, and the spinal
cap/factors/costs/excluded patterns. No candidate pools, session
template or other derivation's history lists, and no prescription
prerequisite (session-time target included).

The set bound is by exercise relevance, not date, for the spinal
trigger: its evaluation counts every costed week in the history, so
every working set of a high-fatigue-spinal or unprojected exercise
travels (slim columns only); region-linked sets travel inside the local
lookback window, the only window the local trigger reads. The core runs
the identical derivation over these facts as `prepare` runs inside a
session document — one code path, corpus-checked for exact equality
against the full document (`tests/test_rust_deload.py`, core unit
tests) — and returns structured facts
(`applied`/`suggestion`/`scheduled`/`evaluation`/`local_standing`, no
human copy, no selection search). `scheduled` carries the due/deferred scheduled event
whether or not the presentation applies or suggests it, so
standing-state surfaces can report a dismissed/deferred event and its
owner decision.

The shell is the same `resolver-cli` binary in one-shot `--deload-only`
mode: one narrow deload document on stdin, one structured facts document
on stdout, then exit. The Python adapter is
`strength_coach/prescribe/rust_deload.py`: it runs the narrow export
through the existing `rust_resolver.cli_path` and
`rust_resolver.timeout_seconds`; there is no daemon, cache or scheduler
job. Prescription stays on the separate full one-shot document, so a
long selection search never blocks a header derivation.

With `rust_resolver.enabled` on, the programme header (and therefore the
nudge, intelligence and weekly-review readers of the header) derives its
deload state through this adapter; a missing binary, a timeout, a
non-zero exit or a core rejection **fails clear** with the rebuild step
named — no Python-helper fallback. Flag off, display paths keep using the
Python helpers unchanged.

Every deload question asked *before* a build uses the same adapter
through `rust_deload.deload_state` / `rust_deload.scheduled_event` (core
flag-on, Python helpers flag-off): the CLI `run` prompt, the web
prescribe, decision and postpone routes, and the iOS/pre-generation
plan-request gate, including whether an earlier deferral asks again for
this issuance. The web resolver preview reads its suggestion from the
build itself. Recording the owner's answer stays an adapter ledger write.
The CLI build always runs under a CLI presentation, so the pre-build
question can never switch the core's own deload derivation off.

CLI `deload status` and the web local-deload cards list the regions whose
local deload qualifies from `local_standing`, through
`rust_deload.local_state`. Those rows are returned even when an accepted
scheduled event or the spinal trigger takes precedence, because the region
is still flaring; they are evidence, not a decision. `local_standing` is
part of the `--deload-only` output only, so the prescription document
schema version is unchanged.

The programme forecast stays on the Python path by owner decision
(2027-01-01): it projects fixed-template sessions and is never a
prescription.

### Build and deploy (odroid)

Nothing extra to build or install: the narrow mode is the `resolver-cli`
binary the prescription path already uses, so the existing deploy
(`cargo build --manifest-path rust/Cargo.toml --release --locked -p
resolver-cli`, `tools/deploy_web.sh`) covers it. The one-shot invocation
closes stdin, so an older binary that predates `--deload-only` fails
clear instead of waiting. The web service does not build the CLI: after
any Rust change, rebuild it in the service checkout and restart the unit.


## Read-only programme and injury context (issue #145)

Read-only surfaces that report the standing programme and active-injury
state take the same narrow path for the parts the core owns. The exporter
builds a **narrow context-only document**
(`rust_export.build_read_only_context_document`): the `calendar` block
(block anchor, block-window session/measured dates, active break intervals,
last session, competition date, long-gap threshold), the raw `undulation`
policy, the `settings.competition` policy and the `safety` block (symptom
rows bounded by the widest entry-age window plus the latest dated and
known-as-of carry-in per region, injury-region link policy, flare policy,
load ceiling, suitability defaults and the pattern projection). It passes
no candidate pools, suitability or constraint rows, training-history or
volume rows, and never calls `build_document`.

The core runs the shared `prepare` helpers for the block week, DUP
cycle/plan, competition window, active regions and the latest known-as-of
back-region row and returns those typed facts (`block_week`, `dup`,
`competition_window`, `active_injury_regions`, `back_flare`) with no
selection search and no human copy. The shell is `resolver-cli
--context-only` (one narrow document on stdin, one facts document on
stdout, then exit); the Python adapter is
`strength_coach/prescribe/rust_context.py`.

With `rust_resolver.enabled` on, the programme header takes its trained
week, DUP cycle/plan and the `competition.window` field from this call
(the competition date and days-until remain adapter calendar facts), and
`features.injury_signal.compute` filters symptom entries known-as-of and
reconciles each region's active status from `active_injury_regions`;
tolerated-session and monitoring/review analytics stay Python display
output. The overview and state `block_week` come from the same core
context, and `programme_current` names the core context as the method for
the trained week, DUP and competition facts. The output's
`back_flare` is the latest known-as-of back-region reading (including a
clean level-0 row); the dated back-flare state and per-candidate
treatment remain in the full session derivation. A missing binary,
timeout, non-zero exit or core rejection fails clear through the shared
process runner, with no Python fallback; flag-off behaviour is unchanged.

The narrow document shares the document schema version (v27) and introduces no
new policy or owner: every field is a slimmed projection of a field
above. The review back-pattern
prompt is a display-only `latest_symptom` read (not a prescription
input), so it stays Python rather than a core-owned fact.


## Read-only volume, under-MEV and exposure facts (issue #145, PR #151)

Implemented in #151 (merged 2026-12-31).

Read-only volume surfaces do not build a prescription document. The exporter
builds a **narrow volume-only document**
(`rust_export.build_read_only_volume_document`) carrying only the clean
historical working sets (set/session/exercise/date/RIR/working flag), the
declared-break, applied-deload and exemption rows in the derivations' union
window, the volume projection needed for grouping and injury links, the
resolved ledger/budget/exposure policy, the weekly band tolerance, under-MEV
enablement, and the bounded known-as-of injury facts (configured regions in
configured order with direct links plus their symptom rows). It carries no
candidate pools, suitability, slots, dwell, DUP, VBT, deload decision, spinal
inputs or unrelated resolver state, and never calls `build_document`.

The core runs the shared `volume_history` weekly-volume, under-MEV and
exposure calculations directly over that document; it never calls
`prepare::prepare()` and never runs assignment search. The same shared
calculations run inside `prepare` from the full document, so canonical and
narrow paths stay one implementation (parity tested in `resolver-core`).
Active injury regions for blocking are derived from the same bounded rows
with the core's known-as-of rules, preserving configured region order and
direct exercise/pattern/muscle/flag matching. The output is typed:
`weekly_volume` (managed groups with target/done sets plus aggregate lower and
upper bands), `under_mev` (group, MEV, average, window weeks, landmark status
and blocked region), and `exposure` (acute/chronic hard-set totals, unrounded
ratio, signal, abstention reasons and note-rounded per-group rows).

The shell is `resolver-cli --volume-only` (one narrow document on stdin, one
facts document on stdout, then exit); the Python adapter is
`strength_coach/prescribe/rust_volume.py`. With `rust_resolver.enabled` on,
`/api/volume`, `/api/exposure`, the progress dashboard, the CLI volume
report, period comparison and the overview method attribution take their
volume landmark/under-MEV/exposure decision facts from this call. Python
keeps descriptive analytics that are not part of that decision contract
(historical charts, per-pattern averages, previous-week exposure ratio,
coverage/session diagnostics, advisories). A missing binary, timeout,
non-zero exit, incompatible schema version or malformed output fails closed;
there is no Python fallback flag-on, and flag-off behaviour is unchanged.


## Read-only weekly spinal cost and continuity calibration (issue #145)

Implemented in #152 (merged 2027-01-01, merge commit `2db86910`).

Read-only surfaces that report weekly spinal cost/cap or the continuity
calibration do not build a prescription document. Two narrow documents
share the current schema version (v27) and introduce no new policy or
owner: every field is a slimmed projection of a field the full session
document already carries. The exporter never calls `build_document`.

- **Weekly spinal cost** — `rust_export.build_read_only_spinal_document`
  carries the current ISO week's clean working sets through the date
  (set/session/exercise/date/load/reps/RIR/working flag), the
  classification of the exercises in them (`pattern`,
  `high_fatigue_spinal`, taxonomy `spinal_cost`, e1RM applicability),
  `max_usable_reps`, the resolved spinal policy (rule costs merged with
  profile overrides, excluded patterns) and the effective cap and band
  factors. The core runs the shared `volume_history::weekly_spinal`
  derivation — the one `prepare` uses — over it and returns the ISO
  `week`, `cost`, `cap`, per-(session, exercise) `contributions` (sets,
  intensity, base cost, factors and cost) and `unknown_cost_exercises`
  (high-fatigue work left uncounted for lack of a base cost). The
  read-only cutoff includes the as-of date; the prescription path keeps
  its before-date cutoff, so work on the session date is counted by a
  read-only report and replaced by a plan.
- **Continuity calibration** —
  `rust_export.build_read_only_continuity_document` carries every clean
  working set through the date (returns are estimated from old gaps, so
  no window bounds it), e1RM applicability, `max_usable_reps`, the
  profile-resolved gap cut-points and fixed multipliers and the
  calibration policy. The core runs the shared `history::fit_continuity`
  derivation — the one `prepare` uses — and returns `n_total`, `applied`
  and the short/medium/long band outcomes (`n`, median, bootstrap CI,
  fixed and effective factor, status, applied, reason). The fit includes
  the as-of date on both paths.

The shells are `resolver-cli --spinal-only` and `--continuity-only` (one
narrow document on stdin, one facts document on stdout, then exit); the
Python adapters are `strength_coach/prescribe/rust_spinal.py` and
`rust_continuity.py`, over the shared dispatch in `rust_read_only.py`.
With `rust_resolver.enabled` on, the workout summary and critique facts
take the week's cost/cap from `--spinal-only` (so the effective profile
spinal cap/costs/factors apply), and `/api/continuity` and the CLI
continuity report take the fit from `--continuity-only` (so the
effective profile continuity settings apply; core statuses
`applied`/`equals_fixed`/`relax_blocked` are reported as the existing
`ok`). Issue #153 (merged in #154, 2027-01-01, merge commit `14612330`)
removed the remaining flag-on re-derivation: the
prescription build excludes the Python `weekly_spinal_cap` predicate
from rule evaluation and renders its descriptive `spinal_cap` block
and `SPINAL_CAP` validation issue from the core's final
`diagnostics.spinal_week` fact (schema v27), so no Python
weekly-spinal calculation runs flag-on; the Python predicate and
engine helpers remain for the flag-off path and the offline audit
checker. The Python continuity fit likewise remains only for the
flag-off engine, and retrospective model validation stays a Python
diagnostic by decision: it re-fits strictly-before prefixes under a
reduced bootstrap to judge the fit, a different question from the
profile-resolved fit this contract states, and it never feeds a
prescription. A missing binary, timeout, non-zero exit, incompatible schema
version or malformed output fails closed; there is no Python fallback
flag-on, and flag-off behaviour is unchanged.


## Fixtures

`fixtures/session-input.json`: synthetic full session (invented data,
incl. choose-one group, dwell seed pinned at 42), parses under
`deny_unknown_fields`, validates against input JSON Schema.
`session-output-resolved.json`: recorded output for it — selection
`synthetic_box_jump`, `synthetic_ssb_squat`, `synthetic_narrow_bench`,
`synthetic_dumbbell_row`, `synthetic_ab_wheel` (core choose-one picks
anti-extension on stable order), band inside, top-set satisfied,
search exhaustive, DUP week 3 (main maximal 1–3, accessory accessory
8–12; power untouched), SSB squat 127.0 kg at maximal reps-low, top
set 131.0 kg at RIR 1, back-offs 111.0 kg, and the under-MEV
`horizontal_pull` obligation adding one set to the dumbbell row
(4×8–12, ledger session sets 4.0, time estimate 46.5 minutes). Core test
asserts assignment/exclusions/search/quality classes match exactly;
dwell draw floats are not compared bit-for-bit (`exp`/`powf` last bits
vary by platform). Exporter test checks synthetic-DB output shape
matches what core parses. Shared contract example for
Rust/Python/future Swift — keep synthetic.

## Tests, lints, CI

```sh
./check.sh rust   # fmt --check, clippy -D warnings, cargo test --locked,
                  # RUSTDOCFLAGS=-D warnings cargo doc, release CLI build;
                  # skips cleanly when cargo is absent
cargo test --manifest-path rust/Cargo.toml --locked
cargo clippy --manifest-path rust/Cargo.toml --all-targets --locked -- -D warnings
python3 tools/build_rust_docs.py   # RUSTDOCFLAGS=-D warnings cargo doc --no-deps --locked
```

The generated rustdoc HTML is bundled into the portfolio's combined documentation site and PDF;
the portfolio's docs build invokes `tools/build_rust_docs.py`. The server-owned
`tools/rustdocs_pdf.py` (installed by the docs extra) renders the same pages as a standalone PDF
with `python3 tools/rustdocs_pdf.py`; it also provides the page collector the combined PDF
imports, so both stay in sync after `cargo doc`.

The Python real-CLI tests hard-code
`rust/target/release/resolver-cli` and skip when it is absent; the
`rust` lane builds it, and the `full` lane builds it and sets
`REQUIRE_RUST_CLI=1` when cargo is present, under which a missing
binary fails instead of skipping (`CI=true` also requires it).

Clippy `all`+`pedantic` workspace lints; test modules allow pedantic.
Tests: per-module unit tests (eligibility reasons/precedence, dwell
cap/weighting/last-choice fold, role classes, evaluator hierarchy and
hard feasibility, search order/pruning/budget, typed infeasibility and
skip rules, programme shaping: DUP fallback/override/power-untouched,
under-MEV add/injury/no-accessory/ceiling/time blocks, warning
shapes), `proptest` properties (pool containment, hard constraints,
choose-one exactly-one, seeded reproducibility, missing-data
neutrality, infeasibility only essential/required), round-trips,
version rejection, unknown fields, fixed-seed fixture selection,
schema sync, CLI behaviour. Python: exporter synthetic tests incl.
raw volume block, previous-choice facts and DUP week-3 /
under-MEV derivation parity; P3 corpus tests
(`tests/test_rust_corpus.py`): generated history at multiple scales
incl. gaps, harness end-to-end against the release CLI when built
(skipped when absent locally, required under CI/REQUIRE_RUST_CLI), validity
negative tests (tampered output caught),
classification/load-bucket/budget-verdict units.

CI: `rust resolver` job in `.github/workflows/ci.yml` (owner-added in
`b4c21cdf`) runs cargo test + clippy, stable toolchain, cargo cache;
the `quality` job builds the release resolver CLI and sets
`REQUIRE_RUST_CLI=1` before pytest. Both run on `main` per branch
policy (no development-branch CI). Development
PRs are therefore checked locally with the fast lane. `./check.sh full`
is optional before a push (it builds the release CLI and sets
`REQUIRE_RUST_CLI=1` when cargo is present); the pre-push hook (`tools/check.py install-hook`)
runs the fast lane.

## Relationship to Python resolver

Python remains production authority (`resolver.py`/`generator.py`/
`beam.py`/`evaluator.py`/`role_quality.py`; `RESOLVER-ALGORITHM.md`):
pools, dwell, bounded beam, lexicographic evaluator building finalists
through full prescription pipeline. Rust keeps principles, changes
mechanisms above, consumes resolved facts instead of reading
config/history — the seam a phone adapter needs too.

Integration is the flagged prescriber below: default off, no shadow
records, no Python fallback. Flag off, production is byte-identical
to the Python resolver path.

## Flagged Rust prescriber (issue #80, next step 2)

Settings → Resolver → **Rust resolver** (`rust_resolver.*`):

- `rust_resolver.enabled` (default **on**) — when on, server-side
  generation (iOS-requested prescribe, web generation, 02:00
  pre-generation, and the resolver preview) runs: export input
  document → Rust CLI subprocess → conversion to the existing
  prescription format. The core also returns conversion candidate
  facts and the full VBT target calibration; Python does not re-derive
  them or run a per-request validity guard.
- `rust_resolver.cli_path` (default `rust/target/release/resolver-cli`,
  relative to the server working directory) and
  `rust_resolver.timeout_seconds` (default 30). The same binary and
  timeout serve the read-only deload preview, the programme/injury
  context and the read-only volume facts (below); there is no separate
  configuration.
- `rust_resolver.seed_override` (default -1 = entropy; pins both
  resolver paths since issue #113 stage 3, key name historical) and the
  existing `rust_resolver.node_budget`.

Deployment on odroid-1: `cargo build --release` in `rust/` (or
`cargo build --manifest-path rust/Cargo.toml --release -p resolver-cli`
from the repo root), confirm the CLI path setting points at the built
binary, then enable the flag. Nothing else to install; the server
spawns the CLI per prescribe, per read-only deload preview and per
read-only context and volume derivation.
The web service does not build the CLI:
after any Rust change, rebuild it in the service checkout and restart
the unit; restarting the service alone leaves the previous binary in
use.

`tools/deploy_web.sh` automates that routine deployment: it fast-forwards
the service checkout's current branch to its upstream (unless `--no-sync`),
rebuilds the locked release CLI, restarts the web unit and checks health,
then restarts `strength-intelligence-mcp.service` (same checkout and CLI;
skipped when not installed or stopped) and checks that it is listening.
Use `--install-deps` when the Python requirements or editable package changed.

**Failure behaviour: fail, never fall back.** A missing or
non-executable binary, a timeout, a non-zero exit, unparseable output,
or a typed infeasibility fails the prescribe with a clear `ResolverBuildError` in the existing
prescribe-failure style. The Python resolver is not consulted as a
rescue. The only rescue is core-owned accessory-only generation
when no eligible main lift exists (below); if that is infeasible it
fails clearly. To return to the other resolver, disable the flag. No extra logging and no shadow records/tables.

**Seed semantics.** Precedence: the
UI seed override pins the seed for debugging and wins over everything;
otherwise a regeneration or rebuild of the same date and session type
reuses the seed stored in the latest stored plan's snapshot
(`generated_session.seed`, legacy `generated_session.rust.seed` still
read, on
the prescription row — CLI `run --force` — or the issued-plan row —
web publish for today, iOS plan worker, pre-generation), looked up in
the `build_prescription` adapter every production entry point funnels
through; otherwise a fresh prescribe draws entropy. `seed_source`
records entropy/override/stored. Amendments copy the snapshot, so the
seed carries over, and a forced substitution/addition (issue #88
part B) resolves its seed with the same precedence without touching
the snapshot. Seeds are 53-bit so every consumer (Python, Swift, web UI)
round-trips them exactly in JSON.

**Conversion.** Items, ordered set groups (top set before back-offs),
warm-up ramps (typed `"warm_up"` in the document; the stored
RIR 6 sentinel, DEC-RIR-01/05, is stamped downstream at the
storage/logging boundary only), the
generated-session snapshot, template/policy/catalogue digests and the
input hash all take the existing shapes, so app/watch/offline/amend/
discard consume a Rust prescription unchanged. Omitted-slot warnings
are carried through with a modified/injury-modified session note.
Every candidate carries a typed `load_fact`; the core validates and
recomputes its base, applies modifiers, and emits the final load or a
typed unknown. Conversion overlays that core outcome for every shape
(e1RM, bodyweight, power/quality-stop, double-progression, time-based,
not-loadable, latest-load, unknown) and never resurrects an
adapter-built load. The item builder receives the final shape (DUP
reps, under-MEV/accessory-fill sets) and only words the core's
provenance facts. An erector dose overrides the load outright (bodyweight at
0 kg).
The `undulation`/`undulation_week`/`under_mev`/`deload`/
`deload_suggestion`/`per_lift_adjustment`/`back_flare_review`/
`exposure_trim`/`volume_management`/`spinal_trim` notes come from
core diagnostics; no Python undulation, under-MEV, injury/per-lift,
deload, back-flare, load-stack or trim reducer runs flag-on. Core
warnings are re-inserted at their documented pipeline positions
(injury/per-lift after conversion, back-flare, load-stack,
exposure/MRV/spinal after VBT attachment, technique, minimum,
deload, time fit, top-set resize, suggestion last). Remaining
Python stage: finalisation and reporting — trim/reduce only, never
re-select. VBT targets are stamped from the core calibration. Technique/minimum/time-fit notes come from core
diagnostics; no Python technique/minimum/time reducer runs
flag-on. An explicitly requested accessory-only/minimum session
is shaped and filled by the core (schema v30, issue #157 B1):
the adapter supplies the whole synthetic cross-template pool,
with the typed `session_fit.minimum.accessories_only`
request, empty required patterns and a non-hinge-day flag; the
core searches them, omits emptied slots, fails typed-infeasible
if all empty, and trims exercise-by-exercise over target.
Accessory-only rescue for a requested session with no eligible
main lift is also supported in the core (essential slots
omitted, explicit warning/notes, accessory fill toward the
YAML target within caps, diagnostics/snapshot/preview outcome,
infeasible rescue fails clearly). Top-set structure is decided
in the core after back-flare/stack/trims at final sets/load/RIR;
no adapter reconcile. Stage order: core deload/
injury precedes back-flare/stack/trims; selection, quality key
and pre-trim notes judge the pre-trim winner, ledger/time the
final trimmed session.
Unsupported shapes fail clearly rather than silently
using the other resolver: applying a stored selection,
and projected forecast items. Each resolved assignment carries
`velocity` (schema v32, #157 C1): the targets the item is printed
with, chosen by the core, or `withheld` for a lift listed in
`vbt.unreliable_exercises`. The host adds provenance and the
calibration id. Each candidate fact states
where its basis and load evidence come from (schema v34, #157 C3), so
the host builds items without reading history. The output's `verdict` (schema v33, #157 C2/C4)
states constraint vetoes, suitability warnings, why an item cannot
be executed, session minutes, the load stack and summary
intensities; `--plan-only` answers vetoes, minutes and intensities
for an amended plan. The weekly volume drop is not applied
flag-on (#157 B5): a drop profile gets the normal session, and
`notes.drop` records that. An illness recovery choice travels as
`session_fit.illness_recovery` (schema v31, #157 B4) and the core
sets the minimum shape with the top set off. Internal
builds that name a template or force `use_resolver=False` (evaluator
candidates, forecast) stay Python by design. Amendment
substitution/addition is not an internal build: flag on, it resolves
through the forced-slot path below.

Known limitations carried over from the experiment:
spinal arithmetic is the scaled PRG-SPINE-001 unit, and a chosen exercise with no
e1RM basis and no earlier working load yields an explicit unknown
load (non-executable). Stage-by-stage ownership is the table
below; deliberate drops are explicit in the prescription notes,
never silently absent, and the documented notes keys are present
(plus `volume_ledger`/`resolver`).

## Stage ownership (issue #88 audit, updated by issue #96)

One owner per stage; nothing runs twice. Stages are (a) in the Rust
flow, (b) Python post-conversion reducers, or (c) explicitly dropped
with the rationale below and a not-applied note. The 15 notes keys
the documented notes carry (`back_flare_review`, `compensation`,
`continuity_calibration`, `drop`, `drop_confirmed`, `exposure_trim`,
`per_lift_adjustment`, `recovery_guard`, `same_date_session`,
`spinal_trim`, `under_mev`, `undulation`, `undulation_week`,
`volume_budget`, `volume_management`) are all present flag-on;
a test asserts flag-off keys are a subset of flag-on.

| Stage | Owner | Notes |
|---|---|---|
| Selection, eligibility, dwell, choose-one | (a) Rust core (safety derivation schema v19, #98 PR 2) | Safety facts are core-derived from raw rows/policy; vetoed/ineligible candidates are hard-excluded in core. Forced substitution maps the core's typed exclusion, no adapter pre-validation. |
| Required-pattern coverage | (a) Rust core + checker | One `covers` semantics everywhere (search, relaxation, validity excuse): volume-target key or raw pattern, so mapped patterns (`squat_unilateral`→`squat`, `hamstring_eccentric`→`knee_flexion`, `power_throw`→`power_jump`) cover their key. |
| Volume band/ledger, spinal cap (scaled) | (a) Rust core | Weekly volume decided in selection; ledger/time describe the final trimmed session. |
| Flare modifier (load/RIR floor) | (a) Rust core (schema v19, #98 PR 2) | The known-as-of flare reading and its severity are core-derived from `safety` symptom rows and the supplied boundary. |
| Competition taper/peak | (a) Rust core (schema v18, #98 PR 1) | Core derives none/peak/taper from the calendar competition date and supplied settings; taper blocks top-set only (no load multiplier), peak pins top RIR 1. |
| Readiness | — | Retired (DEC-READINESS-25); no field anywhere in the schema. |
| Continuity (gap scaling, anchor cap, calibration) | (a) Rust core (schema v14; gap/anchor derivation schema v18, #98 PR 1; calibration fit schema v21, #98 PR 3) | Core derives the gap/anchor from the session date, the candidate's last-used date and basis, then applies the per-exercise gap band (short RIR-only at fixed identity, medium/long fixed multiplier), calibrated factor replacing/relaxing the fixed multiplier when the core-fitted band estimate applied one, RIR bump on every band, anchor cap medium/long, bodyweight set loss (one set, floor one) when the factor reduces and no load can be shed, supplied-base load facts scaled by the factor. The core fits calibration from the raw `history.continuity_sets` rows and YAML gates (schema v21, issue #98 PR 3). Trigger remains the per-exercise gap; the cross-resolver trigger and note-shape differences are recorded in `RUST-VS-PYTHON-RESOLVER.md`. `continuity_calibration` note carries band rows + amended items; `MOD-GAP-001` warning names calibrated returns. |
| Top-set structure | (a) Rust core | Eligibility and the outside-policy classification are core-derived from raw candidate/slot facts (schema v18, #98 PR 1); structure is gated on blockers, an `e1rm` load fact and the derived eligibility fact. The injury-preference safety override is derived after the final session fit from the final prescribed sets: active injury load + outside policy + an ineligible primary becomes `fallback`/`safety_override` under either intent (`RESOLVER-ALGORITHM.md` §8.2, `DEC-RESOLVER-40`); other blockers keep their existing statuses. |
| Injury ceiling + per-lift adjustment | (a) Rust core (ceiling derivation schema v19, #98 PR 2) | Exporter supplies raw safety/history rows/policy and YAML bands/weights; the core derives the per-lift ceiling and component scores (schema v21, #98 PR 3); core derives factor/bump/trigger, steps one band down on a corroborated trigger, shapes top-set groups (bump 1 raises top/back-off RIR, bump ≥2 withholds structure). Supplied-base load facts scale by `supplied_load_ratio` in the core. |
| Back-flare effort hold + erector dose | (a) Rust core (derivation schema v19, #98 PR 2) | Dated back-flare state and per-candidate treatment are core-derived from raw symptom rows, slot override, taxonomy flags and YAML dose policy; hold is max-floor/review, dose ceiling exempt from stack raise, raised main hold blocks top-set. |
| Automatic load-stack cap | (a) Rust core (#96 PR B) | YAML floor supplied; cumulative factor incl. flare/continuity, injury/lift, deload, supplied-load decay. Conversion stamps only real loads. |
| Weekly volume budget / compensation | (c) Dropped | Core only *selects* among fixed-set slots so done+session total lands in the weekly band (symmetric closeness); it does not move/add/trim sets per group, project remaining sessions, add a compensation exercise, or run the drop template. Enabled flags + not-applied status in notes. |
| Under-MEV progression | (a) Rust core (issue #96) | Exporter supplies multi-week landmark facts; each under group is a hard obligation: the core adds `add_sets` to the first eligible accessory assignment in template order whose volume-target key matches (only that item is considered); the main lift takes it only when the shared `top_up.allow_main_top_up` permission is on and no accessory exists. Injury / no eligible accessory / time-target blocks are documented in `diagnostics.under_mev.blocked`, never silently dropped; the time block is judged on the evaluator estimate including earlier additions, so an addition that would breach the time target is blocked up front. Effective sets feed band, ledger, role quality, injury load and time. Documented note/warning shapes: `applied`/`changes`/`exercise_ids`/`injury_blocked`, `MOD-VOL-002`, `MOD-INJURY-001`. Exposure trim skips under-MEV-touched exercises. |
| Exposure trim, MRV volume cap, spinal trim | (a) Rust core (#96 PR B) | Signal/groups/prior sets/prior scaled cost + YAML guardrails/landmarks/bands supplied; non-essential only, documented stage order. Spinal planned intensity = Epley ratio. |
| Undulation (DUP) | (a) Rust core (schema v18, #98 PR 1) | The exporter supplies the raw YAML cycle/scheme policy and calendar facts; the core derives block week, cycle week, session plan, per-slot scheme/fallback/exclusion/override/warning facts and per-scheme top RIRs, then solves loads/top-set/warm-ups at final reps. The Python undulation reducer no longer runs flag-on. `undulation`/`undulation_week` notes, `DUP week …` and maximal-hinge warnings come from core diagnostics. Forced substitution is neutral: the prune disables the raw undulation policy and the forced slot's `allow_top_set`, with session programme facts neutralised. |
| Recovery guard, same-date session | (b) Python reporting (added) | Advisory notes/warnings, no item change. |
| Drop branch, stored selection | Unsupported | Fail clearly (existing behaviour); notes keys present. |
| Warm-ups | (a) Rust core | Core ramps at final/dose load (exact even when empty) replace adapter ramps. |
| Accessory-only rescue | (a) Rust core (schema v15) | Generation only: no eligible main lift omits essential slots, warns explicitly, caps/fills accessory sets toward YAML target within per-slot/volume/MRV/spinal caps; diagnostics/snapshot/preview carry outcome; infeasible rescue fails clearly. Explicit accessory-only request is the separate typed shape (schema v24). |
| Broader forced load shapes | (a) Rust core (schema v15) | Typed `load_fact` validated/recomputed in core for bodyweight/power/double-progression/time-based/not-loadable/latest-load/unknown; invalid facts fail clearly (409 amendment); model-assisted path identical. |
| VBT calibration, target stamping | (a) Rust core + adapter (schema v25) | Core computes the lift/family/pooled target ladder once from raw history for both the per-lift velocity component and the output `adapter.vbt`; the adapter converts targets to its object shape, attaches item targets and persists issued rows. No Python calibration runs flag-on. |
| Finalise | (b) Python | Presentation/finalisation only. |
| Technique throttle, minimum session, time fit | (a) Rust core (#96 PR C) | Exporter supplies request scope + YAML constants fail-fast; core compares technique against the cumulative automatic factor (never a second cut), gates minimum on executability, trims minimum then time fit. Design choices, by principle: an unknown/power load does not disable time fit (the estimate needs sets/rest/warm-ups only); the fit estimate counts core warm-up rungs; a supplied-base positive load counts as technique-capped even if rounding absorbs it; double-progression zero base is judged zero for the minimum gate; protect-off top-set resize reports fallback. See `docs/technical/methodology/TECHNIQUE-THROTTLE.md` and `RUST-RESOLVER-AS-IMPLEMENTED.md`. |
| Seed | Adapter | UI override > stored snapshot seed (same date/type, via `build_prescription`: web prescribe, CLI `--force`, iOS worker, pre-generation) > entropy. |
| Deload | (a) Rust core derivation + arithmetic (issue #98 PR 5, schema v23) | Raw schedule/ledger rows, symptom attribution and resolved policy supplied; core derives scheduled/reactive/local trigger, scope, precedence and presentation composition, applies sets/load/RIR in scope as the most restrictive single factor, suggestion-only when unconfirmed, and blocks top-set structure. Ledger writes and all copy stay adapter-side. No Python deload reducer flag-on. |

## P2 load design (clean-slate modifiers)

Owner decisions: modifiers in core (option B), principles-clean;
load solved at **reps-low** everywhere;
unknown e1RM → null + `needs_load_basis`;
exporter supplies blocker facts; time constants supplied. Standing
principle: no backward-compatibility debt — schema breaks freely.
Issue #88 removed the P2-invented readiness/deload/taper
core modifiers: readiness is retired and taper only blocks the top
set. Issue #96 PRs A+B reintroduce deload, injury/per-lift, back-flare,
load-stack and trims as fact-driven core arithmetic (supplied
facts; YAML constants), not invented
multipliers. No core modifier raises a load (`max_factor` 1.0).

Pipeline for the winning assignment only (`modifiers.rs` →
`programme::reduce_slot` → `top_set.rs` → `loads.rs` → `warmup.rs`;
`volume.rs`/`time.rs` account on final sets):

- **Flare:** level ≥ 2 reduces main/spinal-loading lifts and floors
  RIR; mild flare only floors main-lift RIR.
- **Continuity:** the per-exercise gap picks a band (short:
  RIR-only at the fixed identity; medium/long: fixed multiplier);
  a calibrated band factor replaces/relaxes the fixed one when the
  exported estimate applied it (DEC-CONTINUITY-06). Every band adds
  RIR; medium/long cap adjusted e1RM at the anchor e1RM (+ supplied
  excess) — return loads anchor to last performance, not to a stale
  best. Bodyweight work that cannot shed load loses one set when
  the factor reduces; supplied-base load facts scale by the factor
  through `supplied_load_ratio` in the core (once, never twice).
- **Combined bound:** total factor clamped to
  `[min_factor, max_factor]` whatever stacks. Every rule leaves a
  `modifier_reasons` entry; unknown inputs are neutral limitations.
- **Programme shaping first (issue #96):** the final DUP scheme
  (plan scheme, or fallback for an excluded, non-override candidate;
  power untouched) fixes reps, and the under-MEV plan fixes
  pre-reduction sets, before any load arithmetic. Selection
  accounting uses those sets; the emitted ledger/time use final
  sets after deload/dose and exposure/MRV/spinal trims.
- **Load reduction (issue #96 PR A):** injury-ceiling band factor/
  RIR bump from the supplied YAML bands; a corroborated per-lift
  trigger steps one band down, never further; then an applied
  deload in scope cuts sets (floor, never raises), adds RIR
  (primary-compound cap) and applies its load multiplier as the
  most restrictive single factor against the cumulative factor
  already applied — never multiplied on top of a stricter
  reduction. An unconfirmed scheduled deload is suggestion-only:
  structured outcome, no arithmetic; the adapter composes the
  note/warning. Selection never sees any of this.
- **Back-flare, load-stack, trims (#96 PR B):** after deload, hold
  at the YAML mild/full RIR floor (reviewed when already there),
  cap direct-erector work to the YAML dose on a full flare, raise
  cumulative factors below the YAML stack floor back to it (dose
  exempt), then exposure/MRV/spinal trims. Top-set decided last.
- **Load:** `e1RM / (1 + (final_reps_low + effective_RIR)/30)` at
  the final effective RIR, rounded **down** to the candidate
  increment. Supplied-base load facts scale by `supplied_load_ratio`
  in the core.
- **Top set:** main slot, ≥2 final sets, usable load, core-derived
  `top_set_would_apply` not false, no blocker (applied deload
  derived from the decision fact, taper, flare; blockers are
  checked before the set count). Blocked = `fallback` (preferred) /
  `unsatisfied` (required). Injury-preference safety override
  (outside policy, active injury load on the final prescribed sets,
  either intent) = `fallback`/`safety_override`; other blockers keep
  their existing statuses. Top RIR resolves
  per final DUP scheme (fallback scheme for a fallback candidate;
  session constraint otherwise; peak week pins 1), plus an absorbed
  injury/per-lift bump (up to the supplied
  `max_absorbed_rir_bump`), capped at `fallback_above_rir`; a larger
  bump withholds structure (`adjustment_rir_bump_{n}`); a
  null resolved RIR withholds as outside policy. Groups use final
  reps/sets, ordered top then back-offs; not extra volume.
- **Warm-ups:** supplied percents/reps of heaviest group load, rounded
  down, ascending, below working load, empty-bar rung first when it
  fits. Not working volume.
- **Volume/time:** ledger deficit/surplus vs target and band
  position on final prescribed sets; time =
  `Σ final_sets×(set_seconds+rest) + warmup_sets×warmup_set_seconds`.
  The quality key's volume/time remain selection-time.

All policy constants are supplied in `settings.modifiers` /
`settings.load_adjustment` / `deload.config` / `settings.warmup` /
`settings.time`; core owns arithmetic only. A
missing `injury_preference.level_values` entry reads the neutral
unknown value, never 0.0.

## P3 corpus harness (implemented; first owner run 2026-12-26)

`tools/rust_corpus.py` compares Rust against Python over the **last 36
actual sessions** (owner decision): non-voided sessions of a known type
with working sets, gaps included, nothing filtered for thin history
(fewer than 36 simply yields a smaller corpus, noted in the report).
Per session, as-of its date and type:

1. export the input document reusing `tools/export_resolver_input.py`
   code (fixed dwell seed, default 42);
2. run the Rust CLI, time it, and validate the output with the
   independent checker (`tools/rust_validity.py`: pool containment,
   hard eligibility, dwell cap, choose-one exactly-one with the
   empty-pool skip rules, scaled spinal cap, required patterns
   by distinct slots, scheme fidelity, load consistency — modifiers,
   Epley at final DUP reps-low, rounding down — top-set structure,
   warm-up ramp, volume ledger, time estimate, and programme shaping
   re-derived independently (final DUP scheme/fallback, under-MEV
   obligation and blocks, diagnostics outcomes, DUP/maximal-hinge/
   `MOD-VOL-002`/`MOD-INJURY-001` warnings); a well-formed
   `infeasible` (no undulation outcome, default under-MEV outcome)
   is valid, an `error` never is);
3. re-run Python `engine.build_prescription` as-of and time it (stored
   resolver flag, as production would have; `pending=[]` sink and a
   read-only connection, so nothing persists);
4. classify: `identical` (same exercises/order/sets/reps/RIR, loads
   exact or both unknown), `different_valid` (checker-clean divergence
   — data for owner judgement, with the first diverging hierarchy step
   when diagnostics determine it: pool, eligibility/dwell exclusion, or
   post-selection load/structure; the evaluator step itself is not
   determinable from the Rust quality key alone because the Python
   build exposes no quality key, and the report says so rather than
   guessing), `rust_invalid`, `rust_infeasible_python_ok`,
   `python_failed_rust_ok`, `both_failed` (plus `export_failed` for a
   session whose document would not export);
5. bucket load deltas aligned by exercise occurrence — exact /
   one-increment / within-5% / beyond-5% / incomparable — with
   beyond-5% rows listing the Rust modifier reasons and the Python
   load basis/factor;
6. repeat Rust with entropy (seed omitted, default 3 repeats:
   non-determinism is acceptable, this measures its spread), and for
   budget-bound sessions re-run with `settings.node_budget` raised in
   the document (default ×25, same seed) to check whether best-so-far
   equals the exhaustive winner.

As-of semantics: history, suitability, previous choices, injury and
flare are as-of the session date. Injury and the modifier flare are
*known-as-of*: a symptom reading entered after the export date does
not vote on that date even if dated before it. The dated back-flare
state reads the declared date alone. Both semantics are core-derived
from the raw symptom rows (schema v19). The December 2026
`rust_infeasible_python_ok` ×3 turned out not to be that leak: a
mild (level-1) shoulder flare genuinely active 2–12 Dec emptied
`bench_support`, Python omitted the slot (injury-modified session),
and Rust initially treated the essential support slot as typed
infeasibility. Core now omits empty non-main slots and relaxes
their required patterns (above); re-run: 15 `different_valid`,
0 `rust_infeasible_python_ok`, 1 `both_failed` (main lift itself
injury-emptied — both sides correctly refuse). Dwell counters are
reconstructed from distinct working training days before the date,
modulo the dwell target (exact while the target is unchanged and no
counter was hand-edited). Readiness has no field
(retired); taper/peak resolve in the exporter. DUP, under-MEV,
injury/per-lift and deload facts resolve in the exporter/adapter
and shape in the core (issue #96, schema v7); the corpus build
passes no deload decision, so deload arithmetic is exercised by
unit/prescriber tests, not the corpus. Sessions predating the athlete-profile session
target (`max_session_minutes` unset as-of) classify as `pre_profile`
and are excluded from statistics — no resolver history to judge.
Infeasible sessions dump per-candidate exclusion reasons into the
report. Spinal accounting uses the scaled unit in both paths
(issue #105 item 2).

### First real corpus result (2026-12-26) and the 250k budget

16 comparable sessions (20 `pre_profile`): initially 12
`different_valid`, 0 `rust_invalid`, 3
`rust_infeasible_python_ok` (the omission gap above, since fixed;
re-run 15/0/1 `both_failed`). Rust median 2.29 s on odroid-1 vs Python
23.87 s. Budget bound 7/16 at 200,000; raised re-runs matched
best-so-far 7/7, with exhaustive counts typically 219–223k (outliers
558k/911k). Owner decision: default budget **250,000** — proof on
nearly every session for ~0.4 s — configurable as
`rust_resolver.node_budget` in the web UI (Settings → Resolver →
**Rust resolver** section), read by the exporter into
`settings.node_budget`; `--node-budget` overrides.

### Budget verdict rule

Applied to the measured primary runs, in order:

- **p95 nodes < budget ⇒ `exhaustive_stands`.**
- Else, if the budget binds but **every** budget-bound session's
  raised-budget re-run completed exhaustively with the best-so-far
  selection unchanged ⇒ **`raise_budget`** (report names the smallest
  sufficient budget: the largest exhaustive node count observed).
- Else — a raised re-run still bound, changed the selection, or did
  not run ⇒ **`beam_fallback_design`**: exhaustive at an affordable
  budget is not proven to reproduce best-so-far, so design the bounded
  beam fallback (or a larger budget with measured cost).

Measured caveat (2026-12-26 re-run): at 250,000 the budget binds
3/16 and raised re-runs changed the selection in 2 — but both
changes were a single accessory swap (hyperextension →
back_extension in the erector slot), main/secondary identical.
The verdict rule therefore overstates the materiality; keeping
250,000 with best-so-far is defensible, and a beam fallback is
not justified by accessory-level differences alone.

### Running it on odroid-1 (owner)

From the repo checkout on odroid-1, with the database at its usual
`data/coach.db` (adjust `--db` if yours lives elsewhere):

```sh
cd /path/to/strength-training-app
~/.cargo/bin/cargo build --manifest-path rust/Cargo.toml --release --locked -p resolver-cli
.venv/bin/python tools/rust_corpus.py \
    --db data/coach.db \
    --sessions 36 --seed 42 --entropy-repeats 3 \
    --rust-cli rust/target/release/resolver-cli \
    --out-dir /tmp/rust-corpus-report
cat /tmp/rust-corpus-report/report.md
```

Read-only throughout (database opened `mode=ro`, Python calibration
targets sunk, nothing written but the report). The report contains
real selections and loads: **share it, never commit it**, and delete
`/tmp/rust-corpus-report` after sharing. Useful knobs:
`--entropy-repeats 0` for a faster pass, `--node-budget N` to test a
candidate budget, `--raised-budget-multiplier` / `--rust-timeout-seconds`
if raised re-runs are slow on the ODROID. Synthetic reference point
(this machine, generated 36-session history, defaults): ~110 s wall,
Rust CLI median 0.33 s / p95 0.48 s, Python build median 0.68 s;
ODROID seconds will differ — that difference is part of the verdict.

### Reading the report

`report.md` (human) + `report.json` (full per-session evidence):
corpus accounting (requested/found/excluded), category and load-bucket
counts, node/time median/p95/max, budget-bound rate, raised-budget
match count, selection overlap, entropy spread, the budget verdict,
beyond-5% loads with reasons, a per-session table, and side-by-side
samples. `rust_invalid` is a stop sign (hard-rule breach);
`different_valid` is the interesting pile for owner judgement;
`identical` is not required and its absence is not a failure.

**Implementation status:** harness, checker, classification, verdict
and synthetic tests are implemented and verified on generated history
(36 sessions incl. gaps: 28 `different_valid`, 7
`python_failed_rust_ok`, 1 `both_failed`, 0 `rust_invalid`; budget
bound 22/36, raised re-runs matched best-so-far 21/22, so the
synthetic verdict is `beam_fallback_design` — synthetic pools/dwell,
not evidence about real history). The real-corpus run then produced
15 `different_valid`, 0 `rust_invalid`, 0 infeasible-where-Python-ok,
and the owner judged "it works" (2026-12-26).

## Phases

- **P0 (done, PR #81):** schema (types + JSON Schema), exporter,
  fixtures, CI job. `resolve()` returned typed `not_implemented`.
- **P1 (done, PR #82):** eligibility + dwell + exhaustive search +
  evaluator/role quality (selection; loads stubbed), typed
  infeasibility, property tests, schema v2.
- **P2 (done, PR #83):** clean modifiers in core, loads (Epley at
  reps-low, round down), top-set/back-offs, warm-ups, volume ledger
  with deficit/surplus, time from supplied constants, schema v3.
  Minimum-session rules deferred to P3 judgement (owner decision).
- **Issue #88 part A:** schema v5 (invented readiness/deload/taper
  core modifiers removed), Python-owned stages wired post-conversion
  with the ownership table above, seed reuse on regeneration,
  validity-checker structural hardening, local rust check lane.
- **P3 (this; first real-corpus run 2026-12-26):** corpus harness over
  the last 36 actual sessions: independent validity checker,
  divergence categories (noting the scaled spinal unit
  difference), entropy repeats, raised-budget re-runs and the budget
  verdict rule, sample sessions for owner judgement. Implemented and
  verified on synthetic history; the first real odroid-1 run produced the result below
  and the owner judged "it works" (2026-12-26).
- **Flagged prescriber (issue #80 next step 2, implemented):** the
  `rust_resolver.enabled` path above (on by default since 2027-01-02). Next: the owner
  enables it on odroid-1 and trains on Rust sessions.
- **Issue #96 first PR:** schema v6; DUP and under-MEV move into the
  core (`programme.rs`), and the validity checker re-derives
  programme shaping.
- **Issue #96 PR A:** schema v7; deload + injury/per-lift in core.
- **Issue #96 PR B:** schema v8; back-flare, trims and load-stack
  in core, checker re-derives.
- **Issue #96 PR C:** schema v9; technique throttle, minimum
  session and time fit in core, checker re-derives session fit.
  No adapter policy reducer remains flag-on (VBT/finalise only).
- **Typed policy facts (stacked on PR C):** schema v10; no
  behaviour change intended. Judged facts replace magic
  literals/sentinels the core used to decode: flare severity
  enum (level is provenance, never compared), typed dose
  ceiling (bodyweight is not `0.0`), exposure
  signal / deload scope / e1RM quality / flare state enums,
  class-scale tolerance as `Option` (no serde default, no 0.0
  filler), `choose_one_groups` required, top-set flare blocker
  derived from severity instead of a restamped flag. One
  `EPSILON` for every float comparison; Epley denominator,
  unknown-increment precision and component neutral point are named
  mechanism constants with rationale, not YAML (see "Typed facts
  and named constants"). The DEC-RESOLVER-14 absorbed-bump limit is
  policy and is supplied from YAML (below), as is criterion order:
  no compiled canonical order restates the role-quality YAML, and
  an empty supplied order is rejected on both paths.
- **Typed RIR (stacked on typed policy facts):** schema v11;
  absolute RIR targets/floors/caps/windows are `WorkingRir`
  (0..=5, plain integers on the wire, rejected above 5 at
  decode — a YAML cap cannot widen the effort scale), warm-up
  rungs state `rir: "warm_up"`, and raising a target saturates
  at 5 so no modifier stack can turn a working set into a
  warm-up. The stored RIR 6 sentinel (DEC-RIR-01/05) is stamped
  by the adapter at the storage boundary only. Deltas
  (`rir_add`/`rir_bump`/`continuity_rir_bump`) stay plain
  integers: distances, not targets.

Each phase a PR to `development`.

## Typed facts and named constants (schema v10/v11 audit)

The rule: **policy is supplied, mechanism is named, judgement is
typed.** A number that can move a prescription arrives in the
document from YAML (fail-fast, no code default, both paths). A
judgement the adapter already made (severity, signal, scope,
hinge day) arrives as an enum/bool fact, never as a raw level or
string the core re-judges with its own literals. What remains
compiled in is mechanism or decision-record structure, each a
named constant with its rationale at the definition:

- `evaluator::EPSILON` (1e-9) is the core's one float-comparison
  tolerance. It absorbs representation error only and is far
  below any policy quantity, so no outcome a supplied constant
  could move is decided by it. Deliberately not YAML: a
  configurable tolerance would let config change arithmetic
  identity (when two supplied factors count as equal) without
  changing any policy value. Exact-zero checks survive only
  where exactness is the point (number formatting), annotated.
- Epley divisor 30 (`loads::EPLEY_DIVISOR`): the methodology's
  defining constant; changing it changes what e1RM means. All
  re-solve ratios are quotients of `epley_denominator`, never
  restated formulas.
- `UNKNOWN_INCREMENT_KG` (0.01): rounding precision when the
  equipment increment is unknown; conservative (down only),
  one definition across main solve, top set, warm-ups and
  Python conversion.
- Per-lift component neutral 0.5: the midpoint of the 0..=1
  component scale, neutral by construction; the trigger
  threshold that moves behaviour is supplied YAML.
- The DEC-RESOLVER-14 absorbed-bump limit is **policy, supplied**:
  how much injury/per-lift caution a top set absorbs moves a
  prescription, so it lives in YAML
  (`resolver.top_set.max_absorbed_rir_bump`, currently 1) and
  reaches the Python planner through `ResolverSettings`, the core
  as required `constraints.top_set.max_absorbed_rir_bump` (schema
  v11, no serde/code default), and the checker from the document.
  Missing on either path fails fast; no compiled copy exists to
  drift from the decision record.
- Criterion order is likewise supplied policy: the core keeps only
  the registry of criterion names it can compute
  (`known_criteria`, mechanism); the comparison order arrives from
  `resolver-role-quality.v1.yaml`, and an empty order is rejected
  by the Python loader and core validation instead of falling back
  to a compiled canonical order.
- `role_quality::NEUTRAL` (2), `MAX_FLARE_LEVEL` (3),
  `SUPPORTED_SCHEMA_VERSION` (11) and `WorkingRir::MAX`/`ZERO`:
  an unreachable guard for unknown criteria (filtered before
  scoring; every real neutral is supplied), the symptom scale's
  top, the wire-format version, and the effort scale's bounds.
  Definitions, not thresholds; rationale at each definition.
- Structural counts (top set + back-offs needs at least 2 sets,
  1-based cycle week, zero-set validation), scale bounds
  (stimulus/tax 1..=3 with supplied matrix values), unit
  conversions (seconds to minutes, percent), and arithmetic
  mechanism (SplitMix64/FNV constants, 53-bit unit draw, quality
  micro-quantisation, `%g`/note formatting) are definitions, not
  policy.
- Bounded scores are not sentinels: injury ceiling 1.0 is the
  top of its scale and the factor bands read it as such;
  decay factor 1.0 is "no decay" on a (0, 1] factor. Neither
  encodes a distinct state a typed form would separate.
- `rest_seconds: null` estimates as 0 rest; changing that is
  an estimate-policy change, not a typing fix, and is left for
  its own decision.
- Working RIR 0..=5 (`rir::WorkingRir`, schema v11): the range
  is the effort scale's definition (DEC-RIR-01/05), not a
  policy cap — policy floors/caps arrive in the document and
  may sit inside it, never above it. A warm-up is the distinct
  `Rir::WarmUp` state, so no arithmetic on a working target
  can produce one; `saturating_add` caps raises at 5.

Typed shapes, deliberate: the output `dose` ceiling is typed
(conversion maps bodyweight to `bodyweight_total`);
severity/signal/scope/quality wire strings are unchanged, only
their Rust types are enums; the checker restates the typed
rules.

## Known P2 stubs / open modelling questions

- Volume budget/compensation shaping is a deliberate drop in the
  Rust path (core volume band owns weekly volume), explicit in
  prescription notes. DUP and under-MEV are core-owned since
  issue #96, continuity calibration since schema v14 (ownership
  table).
- Double-progression/bodyweight/power/time-based/not-loadable/
  latest-load/unknown shapes carry typed load facts (schema v15);
  the core validates/recomputes the base, applies modifiers and
  emits the final load or typed unknown. The adapter builder never
  supplies a bypass load.
- `node_budget` default is now 250,000 (owner decision after the
  first real corpus; see above). It still binds on synthetic
  empty-history documents (exhaustive 0.11M–6.57M nodes) and on the
  real-corpus tail (558k/911k sessions), where best-so-far matched
  the exhaustive winner; beam fallback only if best-so-far ever
  misses.
- Volume ledger/time are final-set accounting (template sets plus
  under-MEV additions, minus deload reduction): no
  indirect/fractional sets beyond that, rest defaults to 0 only
  when the scheme carries none. Ledger rows cover constrained
  groups only; deload/dose and exposure/MRV/spinal trims run in the
  core before the ledger/time are assembled, so they describe the
  final prescribed session.
- Explicit accessory-only minimum-session shaping is
  core-owned flag-on (schema v30, typed
  `accessories_only`); accessory-only rescue when no main lift
  is eligible is core-owned (schema v15). Minimum trimming is
  exercise by exercise in reverse order (sets concentrated on
  one exercise to zero/gone, then the next), never round-robin
  thinning; the accessory floor bounds only the last remaining
  item.
- Exposure intensity is a scheme-ratio estimate, not the built
  item's set-weighted intensity; P2 modifiers are not reflected in
  the P1 exposure class.
- Injury load counts only linked exercises with exported weights;
  a missing level value reads neutral, never zero. Dwell rank
  (tie-break) does not reflect per-exercise risk pre-ordering.
- Substitution load resolution (issue #88 part B) is programme-
  neutral (issue #96, #98): the prune disables the raw undulation
  policy and the forced slot's `allow_top_set`, and neutralises the
  session under-MEV/deload facts and the candidate load-adjustment
  facts, so an amended shape never gains DUP reps, an under-MEV set,
  a top set or a reduction. It
  needs no schema change beyond that: the exporter appends one forced `swap-<order>` slot (only
  candidate = the athlete-chosen exercise, amend shape, role main if
  essential else accessory, load source bodyweight/e1RM-if-loadable/
  double-progression, power patterns carry no RIR), the core runs
  first with no adapter pre-validation (issue #98 PR 2) and its
  typed exclusion / invalid-load-fact refusal maps to the
  athlete-actionable error (fail, never fall back, never silently omit;
  bodyweight, power/quality-stop, double-progression, time-based,
  not-loadable, latest-load and no-e1RM-basis shapes resolve through
  the typed fact; inconsistent facts raise `forced_invalid_load_fact`
  and map to 409 on amendment — no hybrid solve), session constraints
  are pruned/neutralised and accessory fallback is disabled so
  the single slot resolves, and conversion uses the core-returned
  candidate facts with a base item built from candidate/taxonomy facts
  (no adapter solver). Detail:
  `docs/technical/methodology/RUST-RESOLVER-AS-IMPLEMENTED.md` §6.1.
- Compiled-constant audit (issue #88): dwell
  target/tau/probability/exploration_floor, modifier constants
  (incl. clamp bounds `core_min_factor`/`core_max_factor` and
  `continuity.anchor_max_excess` from `thresholds.v1.yaml`), spinal
  cap/costs, warm-up/time constants, role-quality
  thresholds/classes, DUP cycle/schemes (incl. the maximal-hinge
  allowlist, main-only schemes, maximal-hinge scheme/warning patterns and
  fallback scheme names) and under-MEV window/add/ceiling/landmarks are all
  YAML-owned and supplied as facts; DUP policy/calendar facts are resolved
  in the core (issue #98 PR 1). The automatic
  load-stack floor is a distinct, stricter guard governing both
  paths from one YAML key (flag-off reducer, flag-on core
  fact); the core clamp bounds modifiers only. No
  code default remains for #96 policy keys (`primary_rir_cap`,
  load-adjustment weights, `load_ceiling`, exposure trim
  guardrails, MRV landmarks, spinal params): missing YAML fails
  fast on both paths.
- Exporter reuses private `generator` helpers; public boundary
  follow-up.

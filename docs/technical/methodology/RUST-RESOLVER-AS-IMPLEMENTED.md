# Rust resolver — mechanism as implemented

**Status:** describes the flagged Rust prescriber as built (issues #80
and #88, stacked PRs #89–#92). It is the "what actually runs" companion
to [`RESOLVER-ALGORITHM.md`](RESOLVER-ALGORITHM.md) (the Python
resolver, still the production authority when the flag is off) and to
[`rust/README.md`](../../../rust/README.md) (input/output document
reference, exporter, corpus harness). Where this document and the code
disagree, the code wins and this document is the bug.

**Scope rule.** The Rust path keeps the Python resolver's principles —
finite explicit pools, hard feasibility before soft comparison,
lexicographic hierarchy with no composite score, one owner per signal,
missing data neutral — and changes mechanisms where the Python
mechanism was an artefact of its implementation (beam search, additive
fallbacks, post-hoc stage stacking). It does **not** aim for identical
prescriptions. Sanity and principle-conformance are the bar; equivalence
is explicitly not required (owner decision, 2026-12-26).

## 1. Shape of the system

```
export (Python) → input document (JSON, schema v5)
  → resolver-cli (Rust: eligibility → dwell → search → evaluator
                  → loads/modifiers/top-set/warm-ups for the winner)
  → independent validity check (Python, rust_validity)
  → conversion to the existing prescription/snapshot format
  → Python post-conversion reducers (Python pipeline order)
  → finalise (unchanged)
```

- `rust/resolver-core` is pure: no I/O, no clock, no config files, no
  history. Everything it may use is resolved into the input document by
  the Python exporter. That seam is what makes a future on-device
  adapter possible without redesign.
- The flag is `rust_resolver.enabled`, default **off**. Flag off is
  byte-identical to the Python path. Flag on covers all server-side
  generation (iOS-requested, web, 02:00 pre-generation, preview); the
  app consumes the converted prescription unchanged.
- **Failure is failure.** Missing binary, timeout, non-zero exit,
  unparseable or invalid output, typed infeasibility: the prescribe
  fails with `ResolverBuildError`. There is no Python fallback, no
  shadow logging, no rescue path. Turning the flag off is the way back.
- Loads are computed once, for the winning assignment only, never
  inside search. Search compares assignments; it does not price loads.

## 2. YAML config authority

**Python YAML is authoritative for every policy value; Rust compiles in
none of them.** The exporter reads YAML/profile config and supplies the
values in the input document `settings`; the core owns arithmetic only.
Changing a YAML value changes flag-on sessions exactly as it changes
flag-off ones. This covers, among others:

| Policy | YAML source | Supplied as |
|---|---|---|
| Role-quality criterion order, class values, thresholds (tolerances, heavy band, e1RM age bands) | `config/resolver-role-quality.v1.yaml` | `settings.role_quality` |
| Dwell target / tau / probability / exploration floor | `config/settings-defaults.v1.yaml` (`resolver.dwell.*`, profile-overridable) | `settings.dwell` |
| Flare multiplier and RIR floors | `config/thresholds.v1.yaml` `modifiers:` | `settings.modifiers` |
| Continuity gap bands, multipliers, RIR bump, anchor excess | `config/thresholds.v1.yaml` `continuity:` | `settings.modifiers` |
| Core modifier clamp `core_min_factor` / `core_max_factor` | `config/thresholds.v1.yaml` `modifiers:` | `settings.modifiers.min/max_factor` |
| Weekly volume targets, band, tolerance | `config/volume.v1.yaml` | `constraints.volume` (exporter-derived done/target per group) |
| Warm-up percents/reps/bar, set seconds, time target | features config, `config/volume.v1.yaml`, profile | `settings.warmup`, `settings.time`, `constraints.time_target_minutes` |
| Undulation (DUP) cycle and schemes | `config/templates/undulation.v1.yaml`, `schemes.v1.yaml` | not exported — Python reducer reads YAML directly (§6) |
| Deload parameters | `config/deload.v1.yaml` | not exported — Python reducer (§6) |

Two values that look alike are deliberately distinct knobs:

- `resolver.dwell.probability` (0.1) is the last-choice demotion
  chance, inherited from Python. `resolver.dwell.exploration_floor`
  (0.1) is the Rust draw's weight floor (§4). Equal defaults are
  coincidence; tuning one must not move the other.
- `modifiers.core_min_factor` (0.75) bounds the combined **core**
  modifier factor (flare × continuity) inside Rust load solving.
  `modifiers.automatic_load_stack_floor` (0.80) is the Python
  automatic load-stack guard over the cumulative factor including
  injury/lift stages; it runs as a post-conversion reducer flag-on and
  in the Python pipeline flag-off, so one YAML value governs both
  paths. The stack floor is stricter because it sees more of the stack;
  planned reductions (deload, technique throttle) run after it and may
  still go below.

Schema breaks are free (clean-slate, no backward-compatibility debt):
unknown `schema_version` is rejected, never guessed.

## 3. Eligibility

Hard pass/fail before everything, first matching reason recorded per
candidate in diagnostics, stable order: pattern disabled → pattern not
permitted (including unclassified) → constraint veto → injury exclusion
→ suitability. Suggestion-only candidates (unrated under `confirm`,
`will_do=false`, `feels_bad=true`) never reach search; the core sees
only assignable candidates and preview filtering is adapter work.

An empty non-main slot or choose-one group is **omitted with a
warning**, essential flag or not — the injury-modified-session
principle (DEC-RESOLVER-38): keep the main lift and every safe slot.
Required patterns only omitted slots could cover are relaxed
structurally (`omitted_required_patterns`, §8). Typed infeasibility is
reserved for the main lift, uncoverable required patterns, spinal cap,
or budget exhaustion with no complete assignment. The algorithm never
quietly improvises a fallback.

Required-pattern coverage has one semantics everywhere — search,
relaxation, and the validity checker's excuse logic all use the same
`covers` rule: a candidate covers its volume-target key or its raw
pattern, so mapped patterns (`squat_unilateral` → `squat`,
`hamstring_eccentric` → `knee_flexion`, `power_throw` → `power_jump`)
cover their key.

## 4. Dwell

Python's bounded factor + deterministic draw + demote-last-choice
collapses into one seeded weighted draw, **within pattern class**
(classes keep catalogue order; dwell never overrides structure):

1. **Cap.** Candidates at/above `dwell.target` rotate out
   (`dwell_cap` exclusion). If every eligible candidate is at cap, the
   pool is kept whole with an `all_at_cap` warning — an empty pool is
   the worse failure.
2. **Weighted ordering.** Weight =
   `exploration_floor + f(count)`, `f(c) = 1 - exp(-c/tau)`. The floor
   keeps zero-dwell lifts reachable; incumbents in their cycle are
   sticky. Sampling is Efraimidis–Spirakis (`u^(1/weight)` keys) from
   a SplitMix64 generator seeded per slot.
3. **Last choice folded in.** The slot's last choice has its weight
   multiplied by `1 - probability`, replacing Python's occasional
   demotion-to-end with a continuous fold. It is retained as fallback,
   never removed.

Weights, keys, last-choice flag and rank are all in diagnostics, so
any ordering is reconstructible. Dwell rank feeds rank cost, the final
evaluator tie-break. Dwell owns repetition/variation; nothing
downstream re-scores it.

**Seed.** Non-determinism is acceptable (owner decision). A fresh
prescribe draws entropy; the seed used is stored in the snapshot
(`generated_session.rust.seed`, with `seed_source`
entropy/override/stored). Regeneration through the production flows
(web re-prescribe, CLI `--force`, iOS request, pre-generation) reuses
the stored seed; the UI override (`rust_resolver.seed_override`) wins
over stored, stored wins over entropy. Amendments copy the snapshot so
the seed survives. Seeds are 53-bit so Python, Swift and the web UI all
round-trip them exactly in JSON.

## 5. Search and evaluator

**Search** is exhaustive DFS over complete assignments — no beam. A
unit is a slot or a choose-one group (exactly one alternative emitted;
coverage and volume count only the chosen one). Units assign
most-constrained-first (fewest dwell-ordered options), options in
dwell-rank order, so the first complete assignment is already a strong
best-so-far. Sound pruning only (never removes the winner): spinal
per-exposure cap (unknown cost prunes — unknown is never zero),
required-pattern bipartite matching, and lexicographic bounding
against the best-so-far prefix. A node budget
(`rust_resolver.node_budget`, default 250,000, web-UI configurable) is
the safety valve: when it binds, the best-so-far returns with
`budget_bound=true` and a warning, or typed
`search_budget_exhausted` infeasibility if no complete assignment was
reached. On the real-history corpus the budget binds on a minority of
sessions and raised-budget differences were single accessory swaps.

**Evaluator** is the typed lexicographic key, greater is better, field
order is the hierarchy — the same hierarchy shape as
`RESOLVER-ALGORITHM.md` §6, with every threshold and class value
supplied from YAML (§2):

1. **Volume band gate** — post-session total inside
   `[band_low, band_high]` beats outside, unconditionally (§7).
2. **Top-set intent** — only a *required* intent left unsatisfied,
   judged on the supplied `top_set_would_apply` fact for the chosen
   main candidate (the session-main eligibility rule lives in that
   fact; `main_lift` alone is not sufficient and must not be used).
   Unknown fact is neutral with a limitation.
3. **Role classes**, main → secondary → accessory, criteria in
   configured order (specificity, exposure, suitability;
   complementarity, volume usefulness, redundancy; coverage,
   productive volume, stimulus-to-fatigue).
4. **Volume closeness** — symmetric per-group error vs target.
5. **Recovery/practicality** — time over target, then active-region
   injury load (missing level value reads neutral, never 0.0), then
   assignment warning count.
6. **Rank cost** (sum of dwell ranks), then stable order.

No additive score anywhere. Missing data is neutral plus a named
limitation in diagnostics, never optimistic.

**Spinal arithmetic** is per-exposure: base cost once per distinct
chosen exercise, `spent` exported in the same units. This is
deliberately simpler than Python's set/intensity-scaled weekly rule.

## 6. Loads, modifiers, and stage ownership

Loads solve at **reps-low**: `e1RM / (1 + (reps_low + effective_RIR)/30)`,
rounded down to the candidate increment. This makes main loads roughly
5% lighter than Python's reps-midpoint solving — accepted by the owner
with the corpus evidence in hand. Unknown e1RM yields a null load with
`needs_load_basis`, never an invented basis.

One owner per stage; nothing runs twice. The full table is in
`rust/README.md` ("Stage ownership"); the load-bearing decisions:

- **Core-owned modifiers:** flare (level ≥ 2 scales main/spinal lifts
  and floors RIR; mild flare floors main RIR only) and continuity
  (medium/long gap multiplier + RIR bump + anchor cap: adjusted e1RM
  may not exceed the last-performance anchor by more than
  `continuity.anchor_max_excess`). Combined factor clamped to
  `[core_min_factor, core_max_factor]`; no core modifier raises a load.
  Continuity is partial vs Python: no short-gap RIR-only band, no
  calibrated factor, no bodyweight set loss — the
  `continuity_calibration` note says not-applied.
- **Readiness** does not exist (retired, DEC-READINESS-25). There is no
  readiness field in the schema; earlier core readiness/taper load
  modifiers were inventions and were removed.
- **Taper** blocks top-set structure only, exactly as in Python; peak
  week pins top RIR 1. No taper load multiplier anywhere.
- **Deload** is the scoped Python reducer post-conversion (sets −1,
  load ×0.90 most-restrictive, RIR +1, suggestion-only until confirmed
  for scheduled deloads). The adapter stamps only the top-set blocker;
  wiring deload into the core as well would double-apply and lose
  scope.
- **Python post-conversion reducers**, in Python pipeline order:
  undulation (§7), per-lift adjustment + injury load ceiling,
  back-flare effort hold/erector dose (core already floored covered
  items; the hold reviews, never cuts twice), automatic load-stack cap
  (§2), VBT targets, exposure/MRV/spinal trims, technique throttle,
  minimum session, deload, time fit, finalise. Reducers only trim or
  reduce; they never re-select. Warm-ups rebuild when a reducer moves
  a load; top-set groups reconcile (one RIR step absorbed by the
  top-set ceiling, more dismantles to straight sets).
- **Top-set structure** is core-owned, gated on blockers plus supplied
  `top_set_would_apply` not false. Blocked required intent is
  `unsatisfied`, preferred is `fallback` — the evaluator gate and the
  emitted structure cannot contradict.

Amendment/substitution load resolution stays Python in v1 (issue #88
part B moves it); flag-on sessions are therefore hybrid on amend until
then. Model-assisted substitution and on-device packaging are later,
separate decisions.

## 7. Volume management and undulation — changed from Python

This is the largest mechanism change and the one most likely to be
misread as equivalence. It is not equivalence.

**Python** selects first, then manages volume afterwards: weekly budget
stage adds/trims sets per group, compensation projects remaining
sessions and can add a compensation exercise, under-MEV progression
detects multi-week below-landmark patterns and adds an accessory set,
and a drop branch can replace the session shape.

**Rust** decides volume **inside selection**: the exporter supplies
per-group target/done sets and the weekly band from
`config/volume.v1.yaml`; the band gate is the first evaluator
component and volume closeness the fourth, so among fixed-set slot
options the search prefers assignments landing the week in band and
near target. The output carries a volume ledger (deficit/surplus vs
target, band position) as the core's pre-trim record.

Consequences, all explicit in prescription notes rather than silent:

- **Budget/compensation: dropped flag-on.** The core cannot move, add
  or trim sets per group, project remaining sessions, or add a
  compensation exercise. `volume_budget`/`volume_management`/
  `compensation` notes record enabled flags + not-applied status.
- **Under-MEV: dropped flag-on.** The band is this-week total only; it
  does not do multi-week landmark detection or add sets (adding sets
  post-conversion would invalidate the core ledger/time estimate).
  `under_mev` note records not-applied when enabled.
- **One-directional trims still run** as Python reducers: exposure
  trim, MRV volume cap, spinal trim remove non-essential work only.
- All 15 Python notes keys are present flag-on (parity-tested), so web
  preview and coaching consumers never read a missing key; dropped
  stages say so in their note.

**Undulation (DUP)** is always used by the owner and is ported: a
Python post-conversion reducer running the same YAML cycle, schemes
and applicability as the Python path, before injury/flare in pipeline
order. Converted Rust loads rescale to scheme reps at the same RIR via
the e1RM identity, so core flare/continuity modifiers are preserved
exactly once and no Python solver rebuild happens; sets, RIR, exercise
and load factor are unchanged, top-set groups rescale with reps
updated, warm-ups rebuild, power slots are untouched.
`undulation`/`undulation_week` notes and the `DUP week N:` warning
match the Python path.

## 8. Snapshot, preview and diagnostics

The converted snapshot is semantics-compatible with the Python
resolver's, because app/watch/offline/amend consume it unchanged:

- `candidate_pools` (in `generated_session` and resolver metadata) are
  the Rust output's **eligible, dwell-ordered** pools
  (`diagnostics.dwell_ordering` entries), never the raw catalogue.
  Slots with no ordered entries are omitted; non-chosen choose-one
  alternatives with an ordered pool are included.
- Preview `rank` is the 1-based position in that ordered pool and
  `alternatives` come only from it — no ineligible, injured, vetoed or
  suggestion-only exercise can appear.
- `omitted_slots` includes every omitted slot, including empty
  choose-one alternatives, with per-reason `excluded` counts mapped to
  the Python omission vocabulary (`active_injury`,
  `unrated_pending_confirmation`, `will_do_preference`, …) and the
  Python cause/label rules (injury only when actually causal).
- `omitted_required_patterns` is carried structurally from core
  output into the modified/injury-modified session notes; warning prose
  is never parsed.
- The persisted `rust` block carries the audit diagnostics:
  exclusions, dwell ordering, search order, search stats, limitations,
  quality key, per-slot modifier reasons / load-unknown reason /
  adjusted e1RM / effective RIR, plus seed, schema version, CLI path,
  volume ledger, time estimate and warnings. The full input document
  and history are **not** stored; the input hash-only rule stays.
- The validity checker (`rust_validity`) independently re-derives hard
  constraints from the input document and must never raise on malformed
  CLI output — malformed shapes return violations, which the prescriber
  converts to a clean `ResolverBuildError`.

## 9. Tests and CI gating

- Rust: unit tests per module, `proptest` properties (pool containment,
  hard constraints, choose-one exactly-one, seeded reproducibility,
  missing-data neutrality), schema sync, CLI behaviour. Clippy
  `all`+`pedantic`, `cargo fmt`, `cargo doc -D warnings`.
- Python: exporter tests (including YAML-mutation tests proving config
  changes reach the document), prescriber tests (stage parity, notes
  parity, pools/preview/omitted diagnostics, seed regeneration through
  the real flow), corpus harness tests.
- **Real-CLI tests must not silently skip.** They locate
  `rust/target/release/resolver-cli`; the check-script Rust lane builds
  it (fmt/clippy/test/doc/release) and the full lane sets
  `REQUIRE_RUST_CLI=1` so a missing binary fails instead of skipping.
- **Gating:** GitHub CI triggers on `main` only (owner branch policy;
  no development-branch CI). The `quality` job installs the Rust
  toolchain, builds `rust/target/release/resolver-cli`, and sets
  `REQUIRE_RUST_CLI=1` before pytest (applied in PR #92), so a missing
  binary fails instead of skipping on that runner. For `development`
  generally, the gate remains local: run `./check.sh full` before
  merge. A green CI that never exercised export → CLI → validity →
  conversion proves nothing about the flag-on path.

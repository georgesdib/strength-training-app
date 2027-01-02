# Rust resolver — mechanism as implemented

**Status:** describes the flagged Rust prescriber as built (issues #80
and #88, stacked PRs #89–#93, part B forced substitution, issue #96
first PR: DUP + under-MEV in the core, issue #96 PR A: deload +
injury ceiling/per-lift in the core, issue #96 PR B:
back-flare, exposure/MRV/spinal trims and load-stack cap in the
core, issue #96 PR C: technique throttle, minimum session
and time fit in the core, the typed-policy-facts follow-up
(judged facts as enums, no magic literals/sentinels in the core,
schema v10), and the typed-RIR follow-up: absolute RIR
targets/floors/caps typed as working RIR 0..=5, warm-ups stated
as `"warm_up"`, schema v11, and continuity calibration in the
for broader forced shapes, schema v15, issue #105 item 3c, and the
top-set safety override plus dead input-stub removal, schema v17;
issue #98 PR 1: raw policy/calendar facts with core-derived hinge day,
block week, DUP cycle/scheme, competition/top-set, exposure and
continuity, schema v18; issue #98 PR 2: raw safety rows/policy with
core-derived injury/flare/back-flare state, eligibility/veto/
suitability/injury facts and per-lift ceiling, forced substitution
core-first with no adapter pre-validation, schema v19; `lift_group_family` removal
and volume-key role-quality grouping, schema v20, issue #113 stage 2; issue #98
PR 3: bounded raw history rows/policy with core-derived last-used, e1RM
basis/decay, load facts/progression evidence, per-lift components and
continuity/VBT calibration, schema v21; schema v22 supplies the adapter-owned
dwell counter in `history.dwell_counts`; issue #98 PR 4 adds raw volume-history
rows/policy with core-derived weekly ledger, under-MEV, exposure, MRV prior
sets and spinal spent/prior, schema v22; issue #98 PR 5 adds raw deload
schedule/ledger rows and resolved trigger policy with core-derived
scheduled/reactive/local trigger and scope, schema v23; explicit accessory-only/minimum
session shape, schema v24; schema v25 adds the output adapter facts
(conversion candidates and the full VBT target calibration) and takes
the independent Python validity guard off the request path; schema v26
adds the optional exact load catalogue (issue #137, below); schema v27
adds the core's final weekly spinal exposure to diagnostics so no
Python weekly-spinal derivation runs on a flag-on build (issue #153,
below); the generic
injury ceiling skips the back-flare region and the independent exclusion
field is removed). It is the "what actually runs"
companion to [`RESOLVER-ALGORITHM.md`](RESOLVER-ALGORITHM.md)
(the resolver principles; the Python resolver remains the
production authority when the flag is off) and to
[`rust/README.md`](../../../rust/README.md) (input/output document
reference, exporter, corpus harness). For a plain-language comparison
of the two resolvers, especially volume handling, see
[`RUST-VS-PYTHON-RESOLVER.md`](RUST-VS-PYTHON-RESOLVER.md). Where this document and the code
disagree, the code wins and this document is the bug.

**Scope rule.** The Rust path keeps the resolver principles —
finite explicit pools, hard feasibility before soft comparison,
lexicographic hierarchy with no composite score, one owner per signal,
missing data neutral — with mechanisms chosen for the core
(exhaustive search, typed quality key, first-class diagnostics).
Sanity and principle-conformance are the bar (owner decision,
2026-12-26).

## 1. Shape of the system

```
export (adapter) → input document (JSON, schema v27)
  → resolver-cli (Rust: eligibility → dwell → search → evaluator
                  → accessory-only rescue decision (when enabled and
                    no eligible main lift) → DUP final scheme +
                    under-MEV sets → accessory fill/cap when rescued
                  → injury/per-lift/deload reduction
                  → back-flare hold/dose → load-stack cap → trims
                  → loads/modifiers/top-set for the winner
                  → technique throttle → warm-ups → minimum session
                  → time fit → top-set group resize)
  → conversion to the existing prescription/snapshot format (candidate facts from the core)
  → VBT targets stamped from the core calibration
  → finalise (unchanged)
```

- `rust/resolver-core` is pure: no I/O, no clock, no config files, no
  history. Everything it may use is resolved into the input document by
  the Python exporter. That seam is what makes a future on-device
  adapter possible without redesign.
  The planned move of adapter decision derivations into the core is tracked
  by issue [#98](https://github.com/georgesdib/strength-training-app/issues/98);
  field ownership is in [RUST-INPUT-OWNERSHIP.md](../reference/RUST-INPUT-OWNERSHIP.md)
  and the host contract is in
  [RESOLVER-DECISION-OWNERSHIP.md](https://github.com/georgesdib/strength-app/blob/development/docs/plans/RESOLVER-DECISION-OWNERSHIP.md).
- The flag is `rust_resolver.enabled`, default **on**. Flag off is
  byte-identical to the Python path. Flag on covers all server-side
  generation (iOS-requested, web, 02:00 pre-generation, preview) and
  amendment substitution/addition re-resolution (§6.1); the app
  consumes the converted prescription unchanged.
- **Failure is failure (owner decision, 2026-12-27, issue #105
  item 3c.4).** Missing binary, timeout, non-zero exit,
  unparseable or invalid output, typed infeasibility: the prescribe
  fails with `ResolverBuildError`. There is no fallback to the other resolver and no
  shadow logging: a silent fallback would mask Rust gaps and break
  seed/snapshot/diagnostics semantics. The weekly volume drop is not
  applied flag-on (issue #157 B5): the build proceeds normally,
  `notes.drop` records it and no drop confirmation is asked. An
  illness recovery choice is sent as a fact
  (`session_fit.illness_recovery`, schema v31) and the core sets the
  minimum shape with the top set off (MOD-ILL-001). No capability matrix/preflight contract will be
  built (item 3d accepted as-is for this single-user system); the
  transparency fix is the web UI labelling Python-only profile
  settings as such (PR #109). The one rescue is inside the Rust core: when no
  eligible main lift exists, generation may resolve an explicitly
  warned accessory-only session (§6.2); if even that is infeasible it
  fails clearly. Turning the flag off is the way back.
- The core also chooses which session to build (`resolver-cli
  --schedule-only`, issue #157 B2/B3), including the accessory-only
  answer when no main lift is eligible. The programme forecast keeps
  the Python scheduler under a parity test.
- Loads are computed once, for the winning assignment only, never
  inside search. Search compares assignments; it does not price loads.
- Read-only deload state flag-on comes from the core through a
  one-shot `resolver-cli --deload-only` call over a narrow
  deload-only document (issue #126 item 1): the programme header
  exports only the raw rows and resolved policy the deload
  derivation reads (relevance-bounded sets/symptoms/projection, no
  candidate pools or prescription prerequisites) and the core runs
  the identical derivation `prepare` runs in a session document,
  corpus-checked for exact equality. A missing binary, timeout or
  core rejection fails clear; flag-off display is unchanged, and
  prescription stays on the separate full one-shot document so a
  long search never blocks the header. There is no daemon, cache or
  scheduler job. The intelligence read-only consumers (training
  overview, programme block summary, weekly review and the
  `strength://programme/current` resource) take their deload facts
  from this header, so they inherit the core derivation flag-on and
  keep the Python helpers flag-off (issue #145, PR #147). The questions
  asked before a build (CLI `run` prompt, web prescribe/decision/postpone,
  iOS and pre-generation plan-request gate) use the same adapter flag-on,
  and the web preview reads the build's own suggestion; the CLI build
  always runs under a CLI presentation, so that question never switches
  the core derivation off. CLI `deload status` and the web local-deload
  cards read the core's `local_standing` rows. The forecast stays on the
  Python path by owner decision (2027-01-01).
  Build/deploy: `rust/README.md` ("Read-only deload (issue #126 item
  1)") — the same binary, nothing extra to install.
- Read-only programme and active-injury context flag-on comes from the
  same binary through `resolver-cli --context-only` over a narrow
  context-only document (issue #145): the programme header takes its
  trained week, DUP cycle/plan and `competition.window` from the core,
  and `injury_signal.compute` filters entries known-as-of and reconciles
  each region's active status from the core's `active_injury_regions`;
  the overview/state `block_week` and the `programme_current` method
  provenance share the same core context. The document carries
  only the calendar, undulation, competition policy and bounded safety
  facts the shared `prepare` helpers read (no candidate pools, history
  or volume), and the core returns typed facts with no selection search.
  Tolerated-session and monitoring/review analytics stay Python display
  output. A missing binary, timeout or core rejection fails clear;
  flag-off is unchanged. The weekly spinal cost/cap and
  continuity-calibration follow-up is below; the review back-pattern
  prompt is a display-only
  `latest_symptom` read, not a core-owned fact. Build/deploy:
  `rust/README.md`
  ("Read-only programme and injury context (issue #145)") — the same
  binary, nothing extra to install.
- Read-only volume, under-MEV and exposure facts flag-on come from the same
  binary through `resolver-cli --volume-only` over a narrow volume-only
  document (issue #145; merged in #151, 2026-12-31): clean historical working sets, bounded
  break/deload/exemption rows, volume projection, resolved ledger/budget/
  exposure policy, weekly tolerance, under-MEV enablement and bounded
  known-as-of injury facts (configured regions with direct links plus symptom
  rows). Candidate pools, slots, dwell, DUP, VBT, deload decisions, spinal
  inputs and other resolver state are absent, and the exporter never calls
  `build_document`. The core runs the shared `volume_history` calculations
  directly over the document, never `prepare::prepare()` or selection
  search, and returns typed weekly-volume, under-MEV and exposure facts.
  Flag-on `/api/volume`, `/api/exposure`, progress dashboard, CLI volume
  reporting, period comparison and overview method attribution use those
  decision facts; descriptive analytics stay Python. A missing binary,
  timeout, incompatible schema or malformed output fails clear; flag-off is
  unchanged. Build/deploy: `rust/README.md` ("Read-only volume, under-MEV and
  exposure facts (issue #145)") — the same binary, nothing extra to install.
- Read-only weekly spinal cost/cap and continuity-calibration facts flag-on
  come from the same binary through `resolver-cli --spinal-only` and
  `--continuity-only` over narrow documents (issue #145; merged in #152,
  2027-01-01, merge commit `2db86910`): the spinal document
  carries the current ISO week's clean working sets through the date, exercise
  classification, resolved spinal policy and effective cap/factors; the core
  runs the shared `volume_history::weekly_spinal` derivation and returns week,
  cost, cap, per-(session, exercise) contributions and unknown-cost exercises.
  The continuity document carries every clean working set through the date,
  e1RM applicability, profile-resolved tiers and calibration policy; the core
  runs the shared `history::fit_continuity` derivation and returns `n_total`,
  `applied` and band outcomes. The spinal read-only cutoff includes the date
  (the prescription path keeps before-date); continuity is inclusive on both.
  Flag-on workout summary and critique facts use the core spinal week/cap and
  flag-on `/api/continuity` and the CLI continuity report use the core fit;
  effective profile settings apply there, core statuses report as the existing
  `ok`, and the `save_allow_relax_fixed` write stays adapter-side. No candidate
  pools, slots, dwell, DUP, VBT, deload decision or other resolver state
  travel, the exporter never calls `build_document`, and malformed/incompatible
  output or a missing binary fails clear; flag-off is unchanged. Issue
  #153 (schema v27; merged in #154, 2027-01-01, merge commit `14612330`)
  removes the remaining flag-on re-derivation on the
  prescription path itself: rule evaluation there excludes the Python
  `weekly_spinal_cap` predicate (the adapter still consumes the other
  verdicts — double-progression decisions, unknown warnings, policy
  outcome — so the outcome no longer counts a Python spinal verdict),
  and finalisation renders the descriptive `spinal_cap` block and the
  `SPINAL_CAP` validation issue from the core's final
  `diagnostics.spinal_week` fact (week, scaled cost at the emitted
  session's final sets, cap, exposure mix; the same derivation the
  spinal trim and minimum gate judge, so a later fit cut is already
  reflected). One accepted edge: Python finalisation's accessory-session
  set cap (`MOD-MIN-001`) can only lower sets after conversion; if it
  binds beyond the core's own cap, the reported cost is a conservative
  upper bound. A missing/malformed fact fails the build clear; there
  is no Python fallback. The Python predicate and engine helpers
  remain for the flag-off path and the offline audit checker, and a
  guard test bombs every Python spinal/continuity helper through a
  flag-on build. Continuity decision (#153 item 3): the Python fit
  stays flag-off-only and retrospective model validation stays a
  Python diagnostic — it re-fits strictly-before prefixes under a
  reduced bootstrap to judge the fit, which the narrow contract's
  profile-resolved through-date fit does not answer, and it never
  feeds a prescription. Build/deploy:
  `rust/README.md` ("Read-only weekly spinal cost and continuity calibration
  (issue #145)") — the same binary, nothing extra to install.

## 2. YAML config authority

**YAML is authoritative for every policy value; Rust compiles in
none of them.** The exporter reads YAML/profile config and supplies the
values in the input document `settings`; the core owns arithmetic only.
One YAML value governs both the flag-on core fact and the
flag-off path. This covers, among others:

| Policy | YAML source | Supplied as |
|---|---|---|
| Role-quality criterion order, class values, thresholds (tolerances, heavy band, e1RM age bands) | `config/resolver-role-quality.v1.yaml` | `settings.role_quality` |
| Dwell target / tau / probability / exploration floor | `config/settings-defaults.v1.yaml` (`resolver.dwell.*`, profile-overridable) | `settings.dwell` |
| Flare multiplier and RIR floors | `config/thresholds.v1.yaml` `modifiers:` | `settings.modifiers` |
| Continuity gap bands (short/medium/long), multipliers, RIR bump, anchor excess | `config/thresholds.v1.yaml` `continuity:` | `settings.modifiers` |
| Continuity calibration gates (minima, CI width, factor floor, relax permission, confidence) | `config/continuity-calibration.v1.yaml` (profile-overridable, web-UI help registered) | `history.continuity_policy` gates + raw `history.continuity_sets`; the core fits the band status/factor; missing key fails fast |
| Core modifier clamp `core_min_factor` / `core_max_factor` | `config/thresholds.v1.yaml` `modifiers:` | `settings.modifiers.min/max_factor` |
| Weekly volume targets, band, tolerance | `config/volume.v1.yaml` | `constraints.volume` (exporter-derived done/target per group) |
| Warm-up percents/reps/bar, set seconds, time target | features config, `config/volume.v1.yaml`, profile | `settings.warmup`, `settings.time`, `constraints.time_target_minutes` |
| Undulation (DUP) cycle and schemes | `config/templates/undulation.v1.yaml` (`fallback_schemes`), `schemes.v1.yaml` (incl. `maximal_hinge_exercise_ids`, `main_only_schemes`, `maximal_hinge_scheme`, `maximal_hinge_warning_patterns`) | raw `undulation` policy + `calendar` facts (§7); missing policy key/unknown scheme fails the export; core derives plan and per-slot schemes |
| Under-MEV window/add/ceiling/landmarks | `config/volume.v1.yaml` | `under_mev` multi-week landmark facts (§7) |
| Deload trigger + prescription parameters | `config/deload.v1.yaml` (profile-overridable; local scope/lookback/confidences in Settings) | `deload.policy` + `deload.config` (§6); per-region attribution scope and exposure load weights from `config/injuries.v1.yaml` |
| Injury-ceiling bands, per-lift weights/threshold | `config/thresholds.v1.yaml` `load_adjustment:` (profile-overridable, Load adjustment settings group) | `settings.load_adjustment` (§6); missing key fails fast |
| Injury-ceiling direct/indirect values | `config/injuries.v1.yaml` `load_ceiling:` (profile-overridable, guarded, both paths; the region carrying `policy.back_flare` is skipped) | resolved into per-candidate `load_adjustment.injury_ceiling` |
| Structural injury policy (flare boundary, back-flare region) | `config/injuries.v1.yaml` (profile-overridable for the Rust resolver only; flag-off keeps the YAML boundary and `low_back`) | `safety.flare_policy` |
| Power-work membership + default quality-stop wording | `config/patterns.v1.yaml` (`power_patterns`, `quality_stop_default`) | forced-slot scheme `power`/`quality_stop`; adapter rebuilds read the registry directly |
| Search node budget | `config/settings-defaults.v1.yaml` (`rust_resolver.node_budget`, profile-overridable) | `settings.node_budget` |
| Injury-preference level values incl. neutral `unknown` | `config/injury-preference.v1.yaml` `levels:` | `settings.injury_preference.level_values` |
| Specificity neutral + exposure ordinal classes | `config/resolver-role-quality.v1.yaml` (`specificity.missing`, `exposure.classes`) | `settings.role_quality.specificity/exposure` |
| Back-flare dose + stack floor | `config/thresholds.v1.yaml` `modifiers:` | `back_flare` facts + `settings.modifiers.automatic_load_stack_floor` |
| Exposure trim guardrails | `config/exposure.v1.yaml` `trim:` | `trims.exposure` |
| MRV landmarks + cap switch | `config/volume.v1.yaml` | `trims.mrv` |
| Spinal cap/costs/band factors | `PRG-SPINE-001` params + profile overrides | `trims.spinal` + candidate `spinal_cost` |
| Technique multiplier/RIR floor/cap | `config/technique-throttle.v1.yaml` | `session_fit.technique` (§6); missing key fails fast both paths, requested or not flag-on |
| Minimum targets/default/floors/set+warm-up seconds/history/accessory max | `config/minimum-session.v1.yaml` | `session_fit.config` (§6); missing key fails fast both paths; `settings.time.warmup_set_seconds` reads the same YAML value |

Power membership is the explicit registry `power_patterns` list, not a compiled pattern set:
moving a pattern into or out of `power_patterns` in
`config/patterns.v1.yaml` is the whole policy change, for the forced
slot, the core's per-candidate `power_work` fact and the flag-off
generic-slot rebuild alike. Template power slots keep their own
per-slot `quality_stop` wording; `quality_stop_default` is only for
power work rebuilt outside a template slot. There is no compiled
fallback wording or pattern set — a patterns document without a
non-empty `quality_stop_default` is a config error. Likewise the
injury neutral is supplied: an active injury preference whose
`level_values` lacks `unknown` is invalid input to the core, never a
compiled-in 0.5, and the exporter compiles in no node budget (the
profile setting, defaulted in settings-defaults YAML, is the source).

**Mechanism, not policy** — constants that stay in code because they
name the machinery, not a coaching choice:

| Constant | Where | Why it is mechanism |
|---|---|---|
| Schema versions (`SCHEMA_VERSION` / `SUPPORTED_SCHEMA_VERSION` = 25) | exporter, offline validity checker, core `input.rs` | Wire-format identity; unknown versions are rejected, never guessed |
| Working RIR range 0..=5 (`rir::WorkingRir`) | core `rir.rs`, exporter/loader validation, validity checker | The effort scale's definition (DEC-RIR-01/05), not a policy cap: YAML floors/caps arrive in the document inside the range; a warm-up is the distinct `"warm_up"` state and the stored RIR 6 sentinel is stamped only at the storage boundary |
| `SEED_MAX` (2^53−1), `FINGERPRINT_VERSION` | prescriber | JSON-safe seed range; input-hash recipe name |
| Omission/infeasibility reason maps | prescriber, validity checker | Translation between reason vocabularies; eligibility policy arrives in the document |
| `EPS` / `EPSILON` float tolerances | validity checker, core evaluator | Representation-error absorption, far below any policy quantity |
| `NEUTRAL` (2) for unknown criteria | core `role_quality.rs` | Guard for criterion names filtered out before scoring; every real neutral arrives in the supplied class scales |
| Epley `/30` | exporter exposure estimate, validity checker, core `loads.rs` | The methodology's defining identity — changing it changes what e1RM means, so it is not a tunable |
| Forced-slot spinal/volume `1_000_000` caps | prescriber prune step | Finite stand-in for "unconstrained" so session-selection constraints cannot bind a single load solve (§6.1) |

Two values that look alike are deliberately distinct knobs:

- `resolver.dwell.probability` (0.1) is the last-choice fold
  strength. `resolver.dwell.exploration_floor`
  (0.1) is the seeded draw's weight floor on both paths (§4). Equal defaults are
  coincidence; tuning one must not move the other.
- `modifiers.core_min_factor` (0.75) bounds the combined **core**
  modifier factor (flare × continuity) inside Rust load solving.
  `modifiers.automatic_load_stack_floor` is the automatic
  load-stack guard over the cumulative factor including
  injury/lift/deload reduction; the core applies it flag-on
  (issue #96 PR B) and the flag-off pipeline applies it, so one
  YAML value governs both paths. No code default remains for the #96
  policy keys (`primary_rir_cap`, load-adjustment weights/
  corroborating, `load_ceiling`, exposure trim guardrails, MRV
  landmarks, spinal params): a missing YAML key fails fast on
  both paths, and registry defaults for those keys derive from
  YAML. The stack
  floor is stricter because it sees more of the stack; the technique
  throttle runs after it and may still go below. The same no-default
  rule covers the PR C keys (technique multiplier/RIR floor/cap,
  every minimum-session value): the config classes require
  every key, and the exporter parses both YAML documents on every
  flag-on export, so an unrequested throttle cannot hide a missing
  key. (Pre-existing defaults in the separate warm-up/volume-budget
  configs are outside the #96 key set; the fit estimate itself reads
  only minimum-session YAML seconds.)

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
Required-pattern coverage is eligibility-aware: a required pattern is
relaxed structurally (`omitted_required_patterns`, §8) when the
surviving eligible units cannot match every requirement to distinct
units — its covering slot was omitted, no eligible candidate in a
surviving slot covers it, or one choose-one unit is the only cover for
two requirements. A pattern no slot's candidates can structurally
cover is never relaxed; it remains `required_pattern_uncovered`.
Typed infeasibility is reserved for the main lift, structurally
uncoverable required patterns, spinal cap, or budget exhaustion with no
complete assignment. The algorithm never quietly improvises a fallback.

Required-pattern coverage has one semantics everywhere — search,
relaxation, and the validity checker's excuse logic all use the same
`covers` rule: a candidate covers its volume-target key or its raw
pattern, so mapped patterns (`squat_unilateral` → `squat`,
`hamstring_eccentric` → `knee_flexion`, `power_throw` → `power_jump`)
cover their key.

## 4. Dwell

One seeded weighted draw, **within pattern class** (issue #113 stage 3).
Structural classes with a known-history candidate come first, then pattern
name; within a class known-history candidates precede never-done ones
(bounded-budget feasibility guard); dwell never overrides structure, and
input candidate order never decides anything:

1. **Cap.** Candidates at/above `dwell.target` rotate out
   (`dwell_cap` exclusion). If every eligible candidate is at cap, the
   pool is kept whole with an `all_at_cap` warning — an empty pool is
   the worse failure.
2. **Weighted ordering.** Weight =
   `exploration_floor + f(count)`, `f(c) = 1 - exp(-c/tau)`. The floor
   keeps zero-dwell lifts reachable; incumbents in their cycle are
   sticky. Sampling is Efraimidis–Spirakis (`u^(1/weight)` keys), where
   `u` is candidate-stable: keyed only by (session seed, slot id,
   exercise id) through the shared hash construction stated in
   `dwell.rs` (FNV-1a framing + SplitMix64 finaliser; mechanism, not
   policy). Adding/removing a collection member never reshuffles
   survivors; canonical exercise id is only the exact-tie fallback.
   Exclusions merge in canonical exercise-id order per slot.
3. **Last choice folded in.** The slot's last choice has its weight
   multiplied by `1 - probability`: a continuous fold. It is retained as fallback,
   never removed.

Weights, keys, last-choice flag and rank are all in diagnostics, so
any ordering is reconstructible. Dwell rank feeds rank cost; exact
final ties use the seeded assignment key (hash of seed + canonical
assignment signature), then canonical order. Dwell owns
repetition/variation; nothing downstream re-scores it. The dwell counter
itself is adapter state (schema v22): the host's mutable
`exercise_dwell_state` value is supplied raw in `history.dwell_counts`;
`candidate_days` feeds only the last-used date. The seed addition made no
wire change: the input already carries `settings.dwell.seed` and
diagnostics already report `seed_used`.

**Seed.** Non-determinism is acceptable (owner decision). A fresh
prescribe draws entropy; the seed used is stored in the snapshot
(`generated_session.seed`, mirrored at `generated_session.rust.seed`
for compatibility, with `seed_source` entropy/override/stored). Regeneration through the production flows
(web re-prescribe, CLI `--force`, iOS request, pre-generation) reuses
the stored seed; the UI override (`rust_resolver.seed_override`) wins
over stored, stored wins over entropy. Amendments copy the snapshot so
the seed survives, and a forced substitution/addition resolves its
seed with the same precedence (override, then the stored plan seed
for the date/type, then entropy) without touching the snapshot.
Seeds are 53-bit so Python, Swift and the web UI all round-trip them
exactly in JSON.

## 5. Search and evaluator

**Search** is exhaustive DFS over complete assignments — no beam. A
unit is a slot or a choose-one group (exactly one alternative emitted;
coverage and volume count only the chosen one). Units assign
most-constrained-first (fewest dwell-ordered options; ties by template
order, which is structural session shape, not candidate order), options
in dwell-rank order (choose-one rank ties by known history, then the
seeded candidate draw keyed by group and exercise, then canonical ids), so the first complete
assignment is already a strong best-so-far. Seeded ordering therefore
also decides which best-so-far a binding node budget returns; the
exhaustive winner only changes on exact hierarchy/rank-cost ties at a fixed seed; because
rank cost derives from the seeded ordering, a different seed can change the winner when
all components above rank cost tie. Sound pruning only (never removes the winner): spinal
scaled spinal cap (unknown cost prunes — unknown is never zero),
required-pattern bipartite matching, and lexicographic bounding
against the best-so-far prefix. A node budget
(`rust_resolver.node_budget`, committed default in
`config/settings-defaults.v1.yaml`, web-UI configurable) is
the safety valve: when it binds, the best-so-far returns with
`budget_bound=true` and a warning, or typed
`search_budget_exhausted` infeasibility if no complete assignment was
reached. On the real-history corpus the budget binds on a minority of
sessions and raised-budget differences were single accessory swaps.

**Search implementation.** DFS order, node-budget accounting and
best-so-far pruning are sequential: the node budget is defined over DFS
visits and pruning uses the running best-so-far, so parallel branch
evaluation would change which best-so-far a budget-bound search returns.
The last unit's leaf keys do not affect pruning or the budget, so that
frontier is evaluated in parallel (Rayon) and folded in option order;
pruning, node/leaf counts and output are unchanged. Parallelism at the
independent-prescription or job level remains available. Leaf key work
has no wire or ranking effect: it skips the spinal and required-pattern
checks the DFS has already proved, and reuses search-scoped
required-coverage, role-order and matching state. Measurements are in
`rust/README.md`; those numbers are the Rust search, not the complete
web/iOS build, which also pays Python export, validation and
calibration.

**Evaluator** is the typed lexicographic key, greater is better, field
order is the hierarchy — the same hierarchy shape as
`RESOLVER-ALGORITHM.md` §6, with every threshold and class value
supplied from YAML (§2). Every complete assignment is priced with its
under-MEV added sets applied (§7): effective sets feed the band gate,
volume error, role-quality volume classes, injury load and time
estimate, and the search band bound stays optimistic by the maximum
managed additions. DUP/under-MEV warnings are not counted in the
warning-count component.

1. **Volume band gate** — post-session total inside
   `[band_low, band_high]` beats outside, unconditionally (§7).
2. **Top-set intent** — only a *required* intent left unsatisfied,
   judged on the core-derived `top_set_would_apply` fact for the chosen
   main candidate (derived from the raw candidate/slot facts; `main_lift`
   alone is not sufficient and must not be used). Unknown fact is
   neutral with a limitation.
3. **Role classes**, main → secondary → accessory, criteria in
   configured order (specificity, exposure, suitability;
   complementarity, volume usefulness, redundancy; coverage,
   productive volume, stimulus-to-fatigue).
4. **Volume closeness** — symmetric per-group error vs target.
5. **Recovery/practicality** — time over target, then active-region
   injury load (missing level value reads the supplied neutral
   `unknown` value, never 0.0 and never a compiled substitute), then
   assignment warning count.
6. **Rank cost** (sum of each candidate's dwell rank), then the seeded assignment tie
   key, then canonical stable order after an exact hash tie. The
   breakdown's `stable_order` is the sorted canonical pairs; the seeded
   key is recomputable from `seed_used` and that signature.

No additive score anywhere. Missing data is neutral plus a named
limitation in diagnostics, never optimistic.

**Spinal arithmetic** is scaled (PRG-SPINE-001, issue #105
item 2, schema v12): each distinct chosen exercise contributes
base cost x set-count band factor (sets aggregated across slots)
x intensity band factor (highest planned intensity: supplied
exposure intensity, else Epley ratio at final reps/RIR), and
`spent` is this week's scaled cost, core-derived from the raw
volume history with the supplied profile-resolved factors (schema v22).
Band factors are YAML policy (`PRG-SPINE-001.params`, web-UI
`spinal.override`), supplied in `constraints.spinal`, fail-fast
when missing. The spinal trim re-judges the final session in the
same unit.

## 6. Loads, modifiers, and stage ownership

Loads solve at **final reps-low** (the DUP scheme's reps-low, §7):
`e1RM / (1 + (reps_low + effective_RIR)/30)`,
rounded down to the candidate increment (reps-low solving,
accepted by the owner with the corpus evidence in hand).
Unknown e1RM yields a null load with
`needs_load_basis`, never an invented basis. Since schema v15 every
candidate also carries a slot-specific typed `load_fact`
(`e1rm`, `bodyweight`, `power_quality`, `double_progression`,
`time_based`, `not_loadable`, `latest_load`, or `unknown`) with the
evidence needed to re-derive its base load: prior load and
`evidence_ref` where history is used, the double-progression
decision where applicable, and a typed unknown reason where no base
load exists. The core validates the fact against scheme/taxonomy/
basis facts and recomputes the stated base; inconsistent facts are
invalid input, not a cue to invent or bypass a load. E1RM facts use
the Epley solve above. Supplied-base facts are scaled in the core by
`supplied_load_ratio` (continuity, injury/per-lift, RIR re-solve,
deload, flare hold and stack raise already folded in) and rounded
down to the candidate increment; technique scaling then applies in
session fit. A fact with no base yields a null load and its typed
unknown reason. Conversion overlays the core load (or core unknown)
for every kind and never resurrects an adapter-built load.

One owner per stage; nothing runs twice. The full table is in
`rust/README.md` ("Stage ownership"); the load-bearing decisions:

- **Core-owned modifiers:** flare (level ≥ 2 scales main/spinal lifts
  and floors RIR; mild flare floors main RIR only) and continuity
  (schema v14: per-exercise gap band — short RIR-only at the fixed
  identity, medium/long fixed multiplier — with a calibrated band
  factor replacing/relaxing the fixed one when the exported
  estimate applied it, RIR bump on every band, anchor cap
  medium/long: adjusted e1RM may not exceed the last-performance
  anchor by more than `continuity.anchor_max_excess`; bodyweight
  work that cannot shed load loses one set when the factor
  reduces; supplied-base load facts scale by the factor in the core). The
  core fits calibration from the raw `history.continuity_sets` rows over
  the full history and the YAML gates (first-return e1RM / pre-gap
  e1RM, SplitMix64 bootstrap CI, DEC-CONTINUITY-06, schema v21, issue
  #98 PR 3); the checker re-derives the same rows and never trusts a
  supplied calibration. Combined factor clamped to
  `[core_min_factor, core_max_factor]`; no core modifier raises a load.
  The `continuity_calibration` note carries band rows + amended
  items; a reducing factor marks the session fatigue-reduced.
- **Readiness** does not exist (retired, DEC-READINESS-25). There is no
  readiness field in the schema; earlier core readiness/taper load
  modifiers were inventions and were removed.
- **Taper** blocks top-set structure only; peak week pins top
  RIR 1. No taper load multiplier anywhere.
- **Deload derivation and arithmetic are core-owned** (issue #98
  PR 5, schema v23): the adapter supplies bounded raw
  schedule/ledger rows, symptom attribution rows and the full
  resolved trigger policy, plus the presentation/issuance/pending
  owner answer as adapter facts; the core derives the due
  scheduled occurrence, acceptance overlay, deferral
  presentability, spinal/local reactive triggers, precedence and
  scope, applies sets −1 (floor, never raises), load ×0.90
  as the most restrictive single factor, RIR +1 (primary-compound
  cap) in scope, blocks top-set structure, and records an
  unconfirmed scheduled deload suggestion-only with no arithmetic.
  It returns structured facts and a structured evaluation
  diagnostic (a failed reactive evaluation is named, never a
  silent negative) and no copy; ledger writes and wording stay
  adapter-side. No adapter deload reducer runs flag-on.
- **Injury ceiling + per-lift adjustment are core-owned** (issue
  #96 PR A; ceiling derivation schema v19, issue #98 PR 2): the
  exporter supplies raw symptom rows, the YAML link table/
  `load_ceiling` policy (the back-flare region is skipped) and bounded raw
  history rows; the core derives the ceiling and the per-lift
  component scores (schema v21, issue #98 PR 3); the core reads the YAML factor
  bands/weights from the document, steps one band down on a
  corroborated trigger, and shapes top-set groups (a bump up to
  the supplied DEC-RESOLVER-14 absorbed limit,
  `resolver.top_set.max_absorbed_rir_bump` YAML policy, raises
  top/back-off RIR; a larger bump withholds structure). Adapter-supplied
  supplied-base load facts (double progression, bodyweight,
  latest-load/time-based/not-loadable reuse) scale in the core by
  the core-decided `supplied_load_ratio`; conversion does not rescale. The
  Per-lift components read full relevant history (the candidate
  group's last working day whenever it was, VBT fallback over every
  velocity-bearing family set), so a stale lift's components may
  reduce a return load, bounded by the load-stack floor and
  continuity.
- **Programme shaping is core-owned** (§7): DUP final scheme and
  the under-MEV added set are decided in the core, before loads;
  no adapter reducer runs flag-on for either. Notes/warnings
  come from core diagnostics.
- **Back-flare, load-stack and trims are core-owned** (issue #96
  PR B, schema v8; typed facts schema v10): the exporter
  supplies raw safety rows and the resolved flare policy; the core
  derives the dated back-flare state, severity from the supplied
  mild/full boundary, and the per-candidate hold/dose policy; YAML
  erector dose as a typed ceiling (bodyweight is its own kind,
  never 0.0), the YAML stack floor, and trim policy (exposure
  guardrails, MRV landmarks in policy order, spinal cap + band
  factors); the exposure signal/groups, MRV prior-7-day sets and
  spinal week/prior scaled cost/mix are core-derived from the raw
  volume history (schema v22, issue #98 PR 4), as are the weekly
  ledger done/target/band, under-MEV judgements with
  injury-blocked groups and spinal spent. Hold is a max-RIR floor (reviewed when
  already there, never a second cut); a full-flare erector dose
  caps sets/load and is exempt from the stack raise; the stack
  cap raises cumulative factors below the floor back to it;
  exposure/MRV/spinal trims then remove non-essential work only,
  in the documented stage order. Selection, quality key and pre-trim
  notes judge the pre-trim winner; ledger/time describe the
  final trimmed session; top-set structure is decided after
  trims at final sets/load/RIR, and a raised main hold blocks it.
  No adapter back-flare/stack/trim reducer or top-set reconcile
  runs flag-on; notes/warnings come from core diagnostics
  (exposure warning names the configured take).
- **Technique throttle, minimum session and time fit are
  core-owned** (issue #96 PR C, schema v9; methodology:
  [`TECHNIQUE-THROTTLE.md`](TECHNIQUE-THROTTLE.md)): the exporter
  supplies the request scope (default main lift, named patterns,
  main+named), YAML constants, per-candidate direct-erector/RIR
  window/rounding increment, raw history rows and spinal
  prior mix; the core compares technique against the cumulative
  automatic factor (most restrictive wins, never a second cut),
  floors/caps RIR including top-set groups, gates minimum on
  executability (unknown/non-positive/non-executable load,
  erector-on-hinge-day, RIR window, scaled spinal cap; chosen
  candidates cannot be constraint-vetoed, so no veto term), then
  trims minimum exercise by exercise in reverse order (sets
  concentrated on one non-essential exercise at a time, to
  zero/gone, then the next, stopping when the target is met —
  never round-robin thinning; the accessory floor bounds only
  the last remaining item, then the optional essential floor)
  and time fit (accessory sets → accessory removal, never the
  last item → essential sets). Notes/warnings
  keep the documented shape and pipeline position; selection/quality
  judge the pre-trim winner, ledger/time the final fitted
  session; the checker reconstructs the winner from
  spinal+minimum+time `removed_slots` and re-derives every
  outcome. No adapter technique/minimum/time reducer runs
  flag-on. An explicitly requested accessory-only/minimum
  session is shaped by the core (schema v30, issue #157 B1): the
  adapter supplies the whole synthetic cross-template accessory
  pool with raw candidate facts, each slot's pattern, the dated
  pattern history and the target (explicit minimum target or
  profile maximum), empty required patterns, a non-hinge-day
  flag and the typed
  `session_fit.minimum.accessories_only` request. The core ranks
  the pool (non-power first, least recently trained, template
  order), keeps the slots that fit the target, searches them
  and fills the winner as in §6.2; it (no main/top-set structure; DUP applies
  the accessory layer), omits slots whose pools injury/veto
  emptied, fails typed-infeasible if every shaped slot empties,
  and trims exercise-by-exercise if the winner exceeds the
  target. The core rejects a typed accessory document carrying
  essential/main slots, required patterns, `include_main` or a
  non-positive target; a normal minimum target stays bound to
  the YAML targets. When the shaped session already fits, the
  minimum outcome is `already_short` with no warning and
  conversion merges the shape provenance (retained/omitted pool
  slots and patterns, fill sets, emptied slots, core trims)
  into the `minimum_session` note as applied. That is distinct
  from the accessory-only rescue in §6.2, which only triggers
  when the requested session has no eligible main lift.
- **Typed policy facts** (schema v10, stacked on PR C): policy
  numbers arrive from YAML fail-fast; judgements arrive typed
  (flare severity, exposure signal, deload scope/source, e1RM
  quality, flare state) and are matched, never re-derived from raw
  levels/strings/session-type names in the core. Absence is typed
  (`Option` tolerance, required `choose_one_groups`), never a serde
  default or 0.0 filler. Schema v18 (issue #98 PR 1) extends core
  derivation to raw policy/calendar facts: hinge day, block week,
  DUP cycle/scheme, competition window/top-set RIR, exposure and
  continuity. Schema v19 (issue #98 PR 2) extends it to raw safety
  rows: severity is derived from the supplied mild/full boundary,
  never a compiled level, and the three as-of semantics stay
  distinct (known-as-of injury/modifier flare, dated back-flare).
  Schema v21 (issue #98 PR 3, on the schema-v20 volume-key
  grouping of issue #113 stage 2) extends it to bounded raw
  history rows: last-used, basis/decay, load facts, per-lift
  components and both calibration fits are core-derived; the
  schema-v22 follow-up supplies the mutable host dwell counter
  in `history.dwell_counts` and stops deriving it from history. The
  e1RM rep caps are supplied policy
  (`history.e1rm_policy.max_reliable_reps`/`max_usable_reps`,
  thresholds YAML, web-UI editable, profile-resolved; the same
  YAML feeds the Python estimate), the VBT fit RIR band is
  `WorkingRir`-typed, and set flags arrive as a typed name list
  (`SetFlag`; unknown names preserved, only known ones judged).
  Schema v22 (issue #98 PR 4) extends it to raw volume-history
  rows/policy: ledger keys are derived from the ordered budget
  target policy and managed groups from the landmarks (no key-list
  duplication in YAML or the document), set rows are read from
  `history.continuity_sets`, and no adapter panel/report/spinal-cost/
  injury-signal derivation remains flag-on.
  The compiled methodology definitions are the Epley divisor
  and the MAD scale.
  Derived blockers (deload, full flare) are not restamped as flags. Remaining compiled constants are mechanism, named
  with rationale: one float `EPSILON`, the Epley divisor,
  unknown-increment precision, the component-scale neutral point,
  scale bounds and structural counts. The DEC-RESOLVER-14
  absorbed-bump limit is policy, supplied from YAML
  (`resolver.top_set.max_absorbed_rir_bump`) to the Python
  planner, the core (required wire field, schema v11) and the
  checker, fail-fast with no compiled copy; criterion order is
  likewise supplied only, empty rejected on both paths (full
  audit in `rust/README.md`, "Typed facts and named constants").
  No behaviour change is
  intended; the fixture output is identical modulo the typed
  `dose` field rename.
- **Typed RIR** (schema v11, stacked on typed policy facts):
  absolute targets/floors/caps/windows are `WorkingRir`
  (0..=5, plain integers on the wire); a supplied value above
  5 — including a YAML technique/deload/per-lift cap — is
  rejected at decode in the core and fail-fast in the
  exporter/loaders, because above the scale there is no effort
  level, only the warm-up state (DEC-RIR-01/05). Warm-up rungs
  state `rir: "warm_up"`; conversion validates the kind and
  drops it, and the stored RIR 6 sentinel is stamped downstream
  at the storage/logging boundary only. Raises saturate at 5
  (`WorkingRir::saturating_add`), so no modifier/bump/deload
  stack can turn a working set into a warm-up; the deload
  capped flag still judges the uncapped raise. Deltas stay
  plain integers.
  Design choices, by principle (sanity first): an unknown/power
  load does not disable time
  fit — the estimate needs sets/rest/warm-ups only and trimming
  sets cannot make a load less executable, so the required time
  ceiling always binds; the fit estimate counts core warm-up
  rungs (finalisation recomputes its own estimate); an
  supplied-base positive load counts as technique-capped even if
  rounding absorbs the cut; a double-progression zero base is
  judged zero by the minimum gate (no builder increment is added
  outside the core); protect-off top-set resize after fit cuts
  reports `fallback`/`fewer_than_two_sets` instead of keeping
  an applied note over cleared groups.
- **Post-conversion stages**: VBT target stamping from the core
  calibration and finalise only. They never re-select.
- **Top-set structure** is core-owned, gated on blockers plus the
  core-derived `top_set_would_apply` not false, an `e1rm` load fact, and sees the final DUP scheme:
  groups use final reps/trimmed sets and the per-final-scheme top
  RIR (fallback RIR for a fallback candidate; null resolved RIR
  withholds as outside policy). Blocked required intent is
  `unsatisfied`, preferred is `fallback` — the evaluator gate and the
  emitted structure cannot contradict. After the final session fit,
  an active injury-preference load (computed from the final
  prescribed sets) and a core-derived `top_set_lift_ineligible` primary
  waive an `outside_policy` top set to `fallback`/`safety_override`
  under either intent (`RESOLVER-ALGORITHM.md` §8.2,
  `DEC-RESOLVER-40`); other blockers keep their existing statuses.

On-device packaging is a later, separate decision.

### 6.1 Amendment substitution/addition — the forced slot (issue #88 part B)

Flag on, `engine.resolve_replacement` (the shared solver behind web
plan amendment substitute/add and the workout-change prefill) no
longer re-solves adapter-side. The athlete already chose the
exercise, so selection is not re-run; the core load-solves one forced
pick:

1. **Export with a forced slot.** The exporter appends one
   `swap-<order_index>` slot whose only candidate is the chosen
   exercise. It joins `all_candidates` even when no template pool
   holds it, so vetoes, injury exclusion, suitability, e1RM basis,
   stimulus and injury regions resolve through the same machinery as
   generation — no stub facts. The scheme is the amended item's shape
   (sets/reps/RIR/rest/essential carried across); role is `main` if
   essential, else `accessory`; permitted patterns are the candidate's
   own pattern by construction; previous choice is null. Load source
   is bodyweight for bodyweight-type work, e1RM for any other loadable
   exercise (essential or not — a requested substitution gets main-lift
   load solving), double-progression only for non-loadable
   non-bodyweight work. Power patterns (listed in `power_patterns` in
   `config/patterns.v1.yaml` via the registry — currently
   `power_jump`/`power_throw`) carry no RIR in the scheme whatever
   shape was carried across (DEC-POWER-02/05), and the scheme's
   quality-stop wording is that document's `quality_stop_default`.
   The candidate's typed `load_fact` is derived for that forced
   scheme: power/quality-stop, bodyweight, double-progression,
   time-based, not-loadable, latest-load reuse, e1RM, or an explicit
   unknown with a typed reason. A forced double-progression pick
   always holds load; it never progresses on an amendment.
2. **Core first, no adapter pre-validation** (schema v19, issue #98
   PR 2). The pruned document runs through the core; its typed
   exclusion — pattern disabled, constraint veto (hard-exclude only),
   injury exclusion, suitability (unrated under require-can-do,
   cannot-do, will-not-do, feels-bad — the block settings only change
   core exclusion wording, neither preference state is ever
   assignable) — maps to `ResolverBuildError` (`forced_ineligible`
   with the named reason and core detail). An otherwise eligible
   pick with an unknown spinal cost (the core prunes it; unknown is
   never zero) refuses the same way.
   **Broader shapes resolve through the same core path (schema
   v15):** bodyweight, power/quality-stop, double-progression,
   time-based, not-loadable, latest-load and no-e1RM-basis picks are
   supported when their typed load fact is consistent. The core
   validates/recomputes the fact and applies modifiers; conversion
   only carries provenance/shape (seconds for time-based work,
   quality-stop wording for power work, bodyweight-total basis where
   applicable) and overlays the core load or typed unknown. There is
   no hybrid adapter solve. An inconsistent fact raises
   `ResolverBuildError` (`forced_invalid_load_fact` /
   `invalid_load_fact`, naming the shape and remedy) before the CLI
   runs; the amendment surface maps it to HTTP 409
   `rust_substitution_failed`. Accessory fallback is disabled in the
   forced prune, so a forced essential pick is never omitted into an
   empty assignment. The amended plan's own whole-session constraint
   check still runs afterwards.
3. **Prune and neutralise session constraints.** The document sent
   to the CLI holds only the forced slot: choose-one groups and
   required patterns empty, volume band tolerance and spinal cap
   stated unbounded (both `1_000_000`: a finite
   "unconstrained" mechanism value, not a policy cap — §2; the
   managed/landmark group lists and raw volume rows stay honest,
   schema v22), top-set
   intent off (an amended item keeps its given shape; set-group
   shaping stays with the caller). Programme facts are neutralised
   too (issue #96, #98): the prune disables the raw undulation policy,
   sets the forced slot's `allow_top_set` false, and disables under-MEV, so an amended shape never gains DUP reps, a DUP
   warning, a top set or an under-MEV set. Those are session-selection constraints and the rest of
   the session is already fixed. Modifier facts are *not*
   neutralised: flare level, continuity anchor and the YAML modifier
   constants reach core load solving exactly as in generation.
4. **Convert using the core-returned candidate facts**, with a base item built
   directly from candidate/taxonomy/load-fact provenance — deliberately
   not an adapter solver. The core load/RIR/warm-ups overlay the base;
   an unknown core load clears set groups and keeps its typed reason.
   Provenance refs carry `rust_forced_substitution`, plus
   `PRG-RIR-001` only for positive e1RM/latest-load work,
   `PRG-DP-001` and evidence for double progression, and evidence for
   latest/time/not-loadable reuse where present. Rust warnings surface
   in the amendment warnings.
5. **Back-flare/stack core-owned, trims/session-fit neutralised.**
   The forced
   candidate's hold/dose treatment and the session back-flare state
   are core-derived from the raw symptom rows, slot override and
   taxonomy flags, so the core holds/doses and stack-caps the
   single item exactly as in generation; no adapter back-flare
   stage runs. Exposure/MRV/spinal trims and technique/minimum/
   time fit are neutralised on prune (session-selection shaping;
   the rest of the session is fixed; YAML constants remain in
   the document). With the current injury links a direct-erector pick
   under an active flare refuses earlier as injury-excluded, so
   the dose binds only if those links or the taxonomy change.
   VBT attaches
   to the final load from the core calibration returned with the
   forced output: a substituted lift with a trustworthy calibration gets its
   target, a stale target is never carried across, and no target is
   invented without calibration.

Flag off, `resolve_replacement` is the untouched Python solver and
no CLI runs. The stored snapshot (and its seed) is carried over by
the amendment unchanged; the forced resolution only reads the stored
seed for its own draw.

**Model-assisted substitution is the same path, not a separate one.**
The suggestion layer is unchanged and proposal-only: the model
returns schema-checked operations (`edit`/`substitute`/`add`, never a
load — `intelligence/model/plan_suggestion.py`), the server previews
them through `plan_amendments.preview_amendment`, and acceptance
(web UI and iOS alike) posts the same operations to the amend
endpoint, which re-runs `plan_amendments.amend_plan`. Both preview
and acceptance funnel through `_prepare_amendment` →
`_build_replacement_item` → `engine.resolve_replacement`, so a
model-suggested candidate the athlete accepts is load-resolved by
the Rust forced slot flag-on exactly like a hand-picked substitution,
with the same core-first refusals surfacing as proposal warnings
at preview and `rust_substitution_failed` at acceptance. A
model-proposed bodyweight, power, double-progression, time-based,
not-loadable or no-e1RM-basis substitute uses the same typed
load-fact path as a manual pick; an invalid fact fails clearly
(409 at acceptance). The model never computes or vetoes a load
(AGENTS.md authority rule).

### 6.2 Accessory-only rescue when no main lift is eligible (issue #105)

Generation documents set `session_fit.accessory_fallback_enabled: true`;
forced substitution/addition documents set it false. Rescue triggers
only when a main-role unit has no eligible candidate. It stays inside
the requested template and keeps the requested `session_type` for
prescription, snapshot and seed identity, while making the shape
explicit everywhere it matters:

- Every essential slot (main and secondary) is omitted; non-essential
  power/accessory/choose-one work remains searchable. Essential
  choose-one alternatives are filtered out in rescue mode. Required
  patterns relax when the surviving eligible accessory units cannot
  cover them — omitted essential/empty slots, no eligible candidate in
  a surviving slot, or a distinct-unit conflict.
- The core emits `accessory_only_fallback` warning prose naming the
  requested session type, omitted essential slots and effective target.
  `diagnostics.accessory_only` is always present with `applied`,
  `status` (`not_applied`/`applied`/`partial`/`infeasible`),
  `main_slot_id`, omitted essential slot ids, effective
  `target_minutes`, before/after minutes, added/capped sets and filled
  rows. Assignments carry `accessory_fill_sets` and
  `accessory_capped_sets`. Snapshot diagnostics and preview parts carry
  the outcome and omitted slots; engine notes record
  `fallback: accessory_only`, requested type, omitted slots/patterns,
  active regions, target, added/capped sets and status. The session is
  marked fatigue-reduced. Injury wording is used only when injury is
  actually causal.
- After selection and under-MEV additions, before reductions/trims/
  session fit, the core caps every winning non-essential slot at YAML
  `accessory_max_sets`, then fills only accessory-role, non-essential,
  non-power slots in deterministic round-robin slot order. Power/
  quality work is not padded to fill the clock. There is no
  separate fallback length: the effective target is the requested
  minimum target when minimum is requested, else the smallest
  YAML minimum-session target (a rescue is the minimum viable
  session), capped by the time-fit target when time fit is
  enabled. The flag-off fallback uses the same smallest
  target/requested target capped by the profile maximum. Fill minutes use session-fit `set_seconds + rest_seconds`
  per set, rounded to one decimal; warm-ups are not counted in the
  fill estimate because ramps are not yet known, and final time fit
  still judges the fitted session.
- Fill stops at caps, not just the clock: per-slot
  `accessory_max_sets`; per-group weekly band high
  (target + max(band minimum, tolerance × target)); total band high
  when volume groups exist; MRV group cap when MRV facts are enabled;
  and the scaled spinal cap including spent cost and filled sets.
  Selection-quality spinal accounting remains pre-fill; the checker
  separately re-derives fill and verifies the filled spinal cap.
- DUP accessory layer and under-MEV may still apply to accessory
  slots, subject to the accessory cap. No main work or top-set
  structure is invented.
- If no searchable accessory units remain, or search is infeasible
  under spinal/required-pattern/budget constraints, the result is a
  typed infeasibility whose detail says the accessory-only rescue was
  attempted and infeasible, with diagnostics status `infeasible` and
  the warning present. Conversion error details include
  `accessory_only: true` when rescue was applied/attempted. There is
  no fallback to the other resolver.

An explicitly requested accessory-only/minimum session is a
different shape (§6.1): the core picks the slots from the
accessory pool under the typed `accessories_only`
request, with its own target and note provenance; §6.2 is
rescue for an otherwise requested session whose main pool is
empty.

### 6.3 Exact load catalogue (schema v26, issue #137)

The offline substitution decision ships with the issued plan. The
v1 scalar contract (one base load plus a phone-side Epley tail)
failed its exactness gate against the forced-substitution path
(2026-12-31, full history: 963/2240 assigned cells mismatched,
660 refused cells with no availability field, effective RIR
differing in 2080 cells), so flag-on issuance carries the exact
table instead (owner option B): `load-catalogue/v2` states, per
taxonomy exercise, the solved load and effective RIR for
essential and accessory shapes over reps 1-20 x RIR 0-5, plus
the set cap/delta, the erector dose, availability with its typed
refusal reason, and VBT targets by rep count. The phone is
lookup only; outside the grid there is no cell and no
extrapolation (a time-based shape above 20 s or a high-rep
accessory shape gets no catalogue load and the server solves on
sync).

Owner decisions: same resolver call (optional `catalogue`
request/response, no separate invocation); iOS issuance only
(web/preview/what-if never request one); best effort (a
malformed request subdocument or derivation failure omits the
catalogue with a typed `load_catalogue_error` beside the
resolved plan, never failing it; missing data is a null cell
with its typed reason, never invented); no Python parity/oracle
(the Python builder remains the flag-off v1 path only, and the
app decodes both versions); no cross-plan caching.

Derivation is a dedicated pass in `catalogue.rs`, not synthetic
sessions through selection/search: each exercise's facts are
derived with the forced path's own primitives (history
basis/decay and load-fact derivation, safety derivation,
eligibility, flare/continuity modifiers, `programme::reduce_slot`,
`loads::solve`) in the forced shape — DUP, under-MEV, deload,
per-lift/injury-ceiling reduction, trims,
technique/minimum/time-fit and top-set structure never apply to
a forced pick, so they never apply to a cell; back-flare
hold/dose, continuity (including bodyweight set loss) and the
load-stack floor do, exactly as online. Raw facts are reused,
not duplicated: working-set history is
`history.continuity_sets` (the basis/evidence derivations filter
it by equivalents and window, so it is the exact row set they
read for any exercise) and VBT targets come from the calibration
the plan already derived. The request adds only what the plan
document bounds to its pools, widened to the taxonomy through
the same exporter builders: static candidate facts,
equivalents/e1RM-applicability, override/withdrawal rows,
latest suitability and matching constraint rows, and the
registry quality-stop wording. The plan blocks are untouched,
so requesting a catalogue cannot move the plan (pinned by
test). Acceptance is Rust-to-Rust consistency with the forced
path, not Python equivalence.

Encoding: cells are row-major arrays (reps outer, RIR inner);
a constant shape broadcasts as a scalar, and the accessory
shape is omitted when identical to essential. The iOS worker
stores the returned object verbatim in
`ios_issued_plan.load_catalogue_json`; server verification of a
client-applied replacement (`prescription_from_catalogue`)
reads v2 exactly as the client does and returns the effective
RIR with the load.

## 7. Volume management and undulation

Volume is decided **inside selection**: the exporter supplies
per-group target/done sets and the weekly band from
`config/volume.v1.yaml`; the band gate is the first evaluator
component and volume closeness the fourth, so among fixed-set slot
options the search prefers assignments landing the week in band and
near target. The output carries a volume ledger (deficit/surplus vs
target, band position) over the final trimmed sets.

Consequences, all explicit in prescription notes rather than silent:

- **Budget/compensation: dropped flag-on.** The core cannot move, add
  or trim sets per group, project remaining sessions, or add a
  compensation exercise. `volume_budget`/`volume_management`/
  `compensation` notes record enabled flags + not-applied status.
- **Under-MEV: core-owned flag-on (issue #96).** The exporter judges
  multi-week landmark status (configured window, sets prior to
  the session date, declared-break
  reset weeks, injury-blocked groups; unobserved groups carry no
  obligation) and exports it as facts. Each under group is a hard
  obligation in the core: add sets to the first eligible assignment in template
  order whose volume-target key matches, accessory first; the main
  lift takes it only when the shared `top_up.allow_main_top_up` policy
  is on and no accessory exists. Injury, no-eligible-accessory,
  and time-target blocks are recorded in
  `diagnostics.under_mev.blocked` with reasons, never silently
  dropped; the time block is judged on the evaluator estimate
  including earlier additions, so the obligation and the time
  target cannot both be silently violated. Effective sets feed
  selection accounting, the ledger (constrained groups only), role
  quality, injury load and time. The documented note shape is
  carried in full (`applied`/`changes`/`exercise_ids`/
  `injury_blocked` plus additive `blocked` when
  enabled-but-unmet), warnings are `MOD-VOL-002` /
  `MOD-INJURY-001`, the touched item carries the `MOD-VOL-002`
  rationale ref, and exposure trim skips touched exercises.
- **One-directional trims are core-owned** (issue #96 PR B):
  exposure trim, MRV volume cap and spinal trim remove
  non-essential work only, from exported facts; the spinal trim
  judges planned intensity by the Epley ratio at final reps/RIR.
- All 15 documented notes keys are present flag-on (tested), so web
  preview and coaching consumers never read a missing key; dropped
  stages say so in their note.

**Undulation (DUP)** is always used by the owner and is core-owned
flag-on (issue #96; derivation schema v18, issue #98 PR 1). The
exporter supplies the raw YAML cycle/scheme policy and the calendar
facts (block start, block-window session and measured-override dates,
active break intervals, last session, long-break threshold). The core
derives the block week (trained ISO weeks, break weeks frozen, long
break stepping back one) and the cycle week/session plan, then per
slot the layer (main when essential, else accessory), plan scheme/reps,
fallback scheme/reps, excluded ids, maximal-hinge override ids (the
allowlist, main-only schemes, maximal-hinge scheme and warning patterns
are YAML-owned; a missing key or unknown scheme fails the export),
maximal-hinge warning ids and per-final-scheme top RIRs. A main-only
scheme on a non-essential slot is pre-resolved to its fallback in core
(the `Schemes.applicable` rule); the candidate-dependent branch is:
excluded and not override-allowed → fallback, otherwise plan scheme.
Power slots carry no DUP and never undulate. Loads, top-set
groups and warm-ups solve at final reps in the core — no post-hoc
rescale, no second modifier pass. Conversion builds the item
at the final shape, so double-progression/bodyweight loads
(prior-load based, reps-independent) and ramps match the
prescribed scheme while core loads overlay.
`undulation`/`undulation_week` notes, the `DUP week N:` warning and
the maximal-hinge (DEC-RESOLVER-04) warning are rebuilt from
core diagnostics; programme warnings do not count in the
quality-key warning count. Flag-off, the undulation and
under-MEV reducers are unchanged.

## 8. Snapshot, preview and diagnostics

The converted snapshot keeps the existing semantics, because
app/watch/offline/amend consume it unchanged:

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
  the documented omission vocabulary (`active_injury`,
  `unrated_pending_confirmation`, `will_do_preference`, …) and the
  documented cause/label rules (injury only when actually causal).
- `omitted_required_patterns` is carried structurally from core
  output into the resolver metadata, and into the
  modified/injury-modified session notes when a slot was omitted;
  warning prose is never parsed.
- The persisted `rust` block carries the audit diagnostics:
  exclusions, dwell ordering, search order, search stats, limitations,
  quality key, undulation, under-MEV, continuity, accessory-only,
  technique, minimum and time-fit outcomes, per-slot modifier
  reasons / load fact / load-unknown reason /
  adjusted e1RM / effective RIR / final sets and reps /
  `dup_scheme_name` / `under_mev_added_sets` /
  `accessory_fill_sets` / `accessory_capped_sets`, plus seed, schema
  version, CLI path,
  volume ledger, time estimate and warnings. Snapshot slot specs
  carry final DUP reps and under-MEV sets. The full input document
  and history are **not** stored; the input hash-only rule stays.
- The offline validity checker (`rust_validity`, tests/tools only) independently re-derives hard
  constraints from the input document — including every candidate
  load fact and final load, accessory-only trigger/fill/cap/outcome/
  warning, programme shaping (final DUP scheme/fallback, under-MEV
  obligation and blocks), technique/minimum/time-fit outcomes,
  removals and warnings, diagnostics outcomes and programme
  warnings — and must never raise
  on malformed
  CLI output — malformed shapes return violations. It is not run by the
  prescriber on the request path. A well-formed infeasible
  output carries no undulation/technique/minimum/time-fit outcome,
  the default under-MEV outcome, and an accessory-only outcome that
  states whether rescue was attempted and infeasible.

## 9. Tests and CI gating

- Rust: unit tests per module, `proptest` properties (pool containment,
  hard constraints, choose-one exactly-one, seeded reproducibility,
  missing-data neutrality), schema sync, CLI behaviour. Clippy
  `all`+`pedantic`, `cargo fmt`, `cargo doc -D warnings`.
- Python: exporter tests (including YAML-mutation tests proving config
  changes reach the document, DUP week-3 maximal facts and under-MEV
  landmark facts), prescriber tests (stage ownership, notes
  shapes, pools/preview/omitted diagnostics, seed regeneration through
  the real flow, programme-note conversion and forced-slot
  neutrality), corpus harness tests (including DUP/under-MEV validity
  tamper cases).
- **Real-CLI tests must not silently skip.** They locate
  `rust/target/release/resolver-cli`; the check-script Rust lane builds
  it (fmt/clippy/test/doc/release) and the full lane sets
  `REQUIRE_RUST_CLI=1` so a missing binary fails instead of skipping.
- **Gating:** GitHub CI triggers on `main` only (owner branch policy;
  no development-branch CI). The `quality` job installs the Rust
  toolchain, builds `rust/target/release/resolver-cli`, and sets
  `REQUIRE_RUST_CLI=1` before pytest (applied in PR #92), so a missing
  binary fails instead of skipping on that runner. For `development`
  generally, the check remains local: run `./check.sh` and the tests
  that cover the change; `./check.sh full` is optional. A green CI that never exercised export → CLI → conversion
  proves nothing about the flag-on path.

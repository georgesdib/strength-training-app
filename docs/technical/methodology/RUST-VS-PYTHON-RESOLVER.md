# Rust vs Python resolver — what actually differs

**Purpose.** One place that explains, in plain terms, how the flagged
Rust prescriber differs from the Python resolver — especially volume
handling, which is where the two designs genuinely diverge. Mechanism
detail lives in
[`RUST-RESOLVER-AS-IMPLEMENTED.md`](RUST-RESOLVER-AS-IMPLEMENTED.md)
(Rust) and [`RESOLVER-ALGORITHM.md`](RESOLVER-ALGORITHM.md) (principles
and Python); this document is the comparison. Where it and the code
disagree, the code wins and this document is the bug. Tracking:
issue #105 (policy gaps), #98 (adapter decision derivation).

**Bar.** The Rust resolver is judged by sanity and conformance to the
resolver principles (finite explicit pools, hard feasibility before
soft comparison, lexicographic hierarchy with no composite score, one
owner per signal, missing data neutral/unknown never optimistic), not
by equivalence with Python output (owner decision, 2026-12-26).
Different prescriptions are expected; unexplained or unsafe ones are
bugs.

## 1. Shape

| | Python (flag off) | Rust (flag on) |
|---|---|---|
| Authority | Python resolver + stage pipeline | Rust core for selection, loads and policy; Python adapter around it |
| Input | Reads DB/config directly | Exporter resolves DB/config/history into one JSON document; core is pure (no I/O, clock, files, history) |
| Search | Beam/additive stages | Exhaustive-first search, node budget (default 250k, web-UI configurable), typed lexicographic quality key |
| Failure | Python errors | Fail, no fallback: missing binary/timeout/invalid output/typed infeasibility fails the prescribe |
| Determinism | Seeded: entropy per fresh prescribe, stored in snapshot, regeneration reuses it; pinned in tests/benchmarks | Same seed model and hash construction; entropy seed stored in snapshot, regeneration reuses it |
| Loads | Solved in pipeline, reps-mid | Solved once for the winning assignment, at reps-low (~5% lighter mains, owner-confirmed) |
| Substitution | Python re-resolution | Forced single-slot Rust re-resolution for e1RM, bodyweight, power/quality-stop, double-progression, time-based, not-loadable, latest-load and explicit-unknown shapes via typed load facts; invalid facts fail clearly (409 on amendment), no hybrid |
| No eligible main lift | Python accessory-only fallback shape | Rust accessory-only rescue inside the requested template: essential slots omitted with warning/notes, accessory fill toward the YAML target within per-slot/volume/MRV/spinal caps, diagnostics/snapshot/preview explicit; infeasible rescue fails clearly, no Python fallback |

The Python wrapper around Rust is adapter, not policy: exporter
(DB/config → document), conversion (output → prescription/snapshot),
independent validity checker, request handling. Issue #98 PR 1 moved
the hinge day, block week, DUP cycle/scheme, competition window and
top-set RIR, top-set eligibility facts, exposure inputs and continuity
gap/anchor into the core; those are derived from raw policy/calendar
facts (schema v18). Issue #98 PR 2 moved injury/flare/back-flare
state, eligibility/veto/suitability/injury facts and the per-lift
injury ceiling into the core from raw safety rows/policy (schema
v19), and deleted the substitution pre-validation duplicate: the
core's typed exclusion is the refusal reason (a veto is now a
hard-exclude constraint only, so cannot-do reports `cannot_do` — owner accepted 2026-12-29, eligibility unchanged).
Issue #98 PR 3 moved last-used, the e1RM basis/decay, load
facts/progression evidence, per-lift components and the
continuity/VBT calibration fits into the core from bounded raw
history rows/policy (schema v21). The dwell counter stays an adapter
fact: schema v22 supplies the mutable `exercise_dwell_state` value in
`history.dwell_counts` (raw, no modulo), matching the Python path.
Issue #98 PR 4 moved the history-derived volume/trim facts — weekly
ledger done/target/band, under-MEV judgements including injury-blocked
groups, exposure signal/groups/abstentions, MRV prior sets and spinal
week/prior/mix/spent — into the core from raw volume rows/policy plus
the continuity set rows (schema v22); profile landmark/MRV overrides,
profile set accounting and profile spinal factors now reach those
derivations flag-on. Issue #98 PR 5 moved the deload decision —
scheduled/reactive/local trigger, scope, precedence and
presentation composition — into the core from raw schedule/ledger
rows, symptom attribution and resolved policy (schema v23);
acceptance/deferral/issuance ledger writes and all deload copy
stay adapter-side. Flag-on, read-only decision surfaces use the
core's `--deload-only` call (#126); only the programme forecast stays
on the Python path, by owner decision.
The field-by-field ownership ledger is
[RUST-INPUT-OWNERSHIP.md](../reference/RUST-INPUT-OWNERSHIP.md) and the
cross-repository host-adapter contract is
[RESOLVER-DECISION-OWNERSHIP.md](https://github.com/georgesdib/strength-app/blob/development/docs/plans/RESOLVER-DECISION-OWNERSHIP.md).

## 2. Volume handling — the real difference

Net: **Python plans the week, then patches the session. Rust
optimises the session given the week so far.**

### Python: weekly volume budget and compensation

1. The resolver selects exercises and loads from the template.
2. A separate volume-budget stage then computes weekly per-group hard
   sets done plus planned, and *projects* the remaining sessions of
   the week using the athlete-profile `sessions_per_week_target`.
3. It allocates against weekly targets/caps: trims sets from
   over-target groups, tops up under-target groups (accessories first;
   main lifts only when the shared `top_up.allow_main_top_up` policy is
   on), and can add a **compensation exercise outside the
   template** if a group is severely under.
4. Athlete-profile keys control it: `volume_budget_enabled`,
   `main_lift_policy`, `sessions_per_week_target`.

Strength: explicit cross-session weekly accounting. Weakness: post-hoc
patching — sets and exercises change after selection, which can
invalidate time/load assumptions and makes the budget a second volume
owner alongside the resolver.

### Rust: band, ledger, under-MEV, caps — inside selection

1. The exporter supplies raw week-so-far rows and resolved policy
   (landmarks MEV/MAV/MRV, band tolerance, spinal cap/factors, time
   target); the core derives volume done/target/band, the under-MEV
   obligation and scaled spinal cost spent (schema v22).
2. Search evaluates complete assignments. Band closeness in the
   quality key prefers assignments that bring weekly volume toward
   target, so under-target patterns are favoured when a slot can cover
   them; the ledger counts final sets; scaled spinal cost (base ×
   set-count band × intensity band, PRG-SPINE-001) is a constraint.
3. Set counts change only through specific mechanisms, each with one
   owner:
   - **Top-up:** the under-MEV obligation adds an accessory set
     (hard obligation, blocked only by injury/time/set-ceiling, with
     the block documented). Main-lift top-up is opt-in
     (`top_up.allow_main_top_up`, default on); accessory is tried
     first, main only if no eligible accessory exists.
     Under-MEV has no per-item ceiling; the weekly budget keeps its
     own `budget.top_up_max_sets_per_item_main` and
     `budget.top_up_max_sets_per_item_accessory` ceilings (both 5 by
     default).
   - **Trim:** deload cuts scoped sets (−1, load ×0.90, RIR +1);
     exposure/MRV/spinal trims cut over caps (accessories first, main
     protected unless a safety cap forces); back-flare dose hold;
     session-fit trims/removes to the time target, minimum-session
     floor protected.
4. There is **no projection** of remaining sessions, **no compensation
   exercise**, and no general top-up/trim allocation. The
   volume-budget athlete-profile keys above are inert flag-on, and
   plans carry no `volume_budget` or `compensation` note. The weekly
   `volume_panel` note is computed for every normal session whatever
   the budget switch says; accessory-only sessions have none (issue
   #105).

Strength: selection, volume, spinal cost and time are jointly
consistent, one volume owner. Weakness: no cross-session planning —
if every template pattern is already at target while another pattern
(not in this template) is under, Rust will not invent a slot. Finite
pools are a principle: the template is the structure authority, and
cross-template balancing happens over the week through session-type
rotation, not within a session.

### Under-MEV vs over-MAV asymmetry

Under-MEV is a hard obligation (add a set unless blocked). Over-MAV/
MRV has no symmetric hard obligation: over-band assignments are
penalised in the quality key and exposure/MRV/spinal trims cut sets
over caps. Under is "must add", over is "prefer less, cap the excess".

### Warnings

A top-up, main or accessory, is never silent: the `MOD-VOL-002`
warning/note names the exercise and added sets. Programme warnings
(DUP week, DEC-RESOLVER-04 maximal-hinge) are excluded from the
quality-key warning count — they are consequences of the prescribed
programme, not evidence a candidate is worse, and counting them would
let search evade the programme.

## 3. Other policy differences

- **DUP/undulation:** the core derives the block week, cycle week,
  plan and per-slot scheme from the raw YAML policy and calendar facts
  (issue #98 PR 1), then solves loads at final DUP reps. Python applied
  undulation as a post-selection reducer rescaling loads. Same schemes,
  jointly consistent loads in Rust.
- **Deload:** trigger, scope, precedence and arithmetic are
  core-owned (issue #98 PR 5, schema v23); the scheduled/reactive/local
  triggers and scope derive from raw schedule/ledger rows, symptom
  attribution and resolved policy, and the core applies the scoped
  sets/load/RIR arithmetic. Acceptance/deferral/issuance ledger writes
  and all copy stay adapter-side; suggestion-only until confirmed, as
  in Python. The Rust trigger uses the profile-resolved spinal cap;
  flag-off Python's reactive deload evaluation still reads the
  rule-document cap, so that trigger use of the override is Rust-only.
- **Competition/taper:** blocker-only plus peak RIR in core; there is
  no taper load multiplier in either resolver.
- **Accessory-only rescue and broader forced shapes:** ported
  (schema v15, issue #105 item 3c). When generation has no eligible
  main lift, the Rust core omits essential slots, warns explicitly,
  fills accessory sets toward the minimum-session target
  (requested minimum, else smallest YAML minimum target, capped by time fit;
  no separate fallback length) within per-slot, volume-band,
  MRV and spinal caps,
  and records the outcome in diagnostics, snapshot and preview. If
  even the accessory session is infeasible, it fails clearly rather
  than falling back. An explicitly requested accessory-only/minimum
  session is supported flag-on (schema v24): the same adapter
  minimum-session shape (cross-template accessory pool,
  least-trained ranking, fill to the requested target within the
  accessory cap) supplies shaped slots and the typed
  `accessories_only` request, and the core searches/omits/trims
  them; Python instead assigns inside the frozen shape with its
  beam/evaluator. Minimum trimming on both paths is exercise by
  exercise in reverse order (sets concentrated on one exercise
  to zero/gone, then the next), never round-robin thinning.
  Forced substitution now
  covers bodyweight, power/quality-stop, double-progression,
  time-based, not-loadable, latest-load and no-e1RM-basis shapes:
  the adapter supplies a typed `load_fact` with evidence/decision/
  unknown reason, the core validates and recomputes its base and
  applies modifiers, and conversion never resurrects an adapter
  load. Invalid facts fail clearly (409 through amendment);
  model-assisted substitution uses the identical path.
- **Continuity:** ported (schema v14, issues #104/#105). The
  exporter judges the calibrated retention factor from completed
  return sessions (full history, same compute as flag-off) and
  stamps it as a typed fact with its YAML gates; the core applies
  calibrated-else-fixed per band, the short-gap RIR-only band,
  bodyweight set loss and supplied-load scaling, and emits the
  `continuity_calibration` note (band rows + amended items) and
  `MOD-GAP-001` warning. Remaining differences: the trigger is the
  per-exercise gap in Rust vs global days since the last session
  in Python; the anchor cap is Rust-only (medium/long); effective
  RIR saturates at 5 in Rust vs Python's continuity cap of 4; and
  calibration is computed on every export (per-exercise winners
  are unknown before selection), where flag-off computes it only
  after a global gap. Python therefore leaves the
  `continuity_calibration` note null without a global gap, while
  flag-on Rust always emits the band rows plus per-item entries.
  The core also solves a core-solved load at the final effective
  RIR, so a continuity RIR bump lowers that load; Python's
  continuity stage raises RIR and scales the load factor without
  re-solving the load at the higher RIR (its short-gap test keeps
  the load).
- **Injury/flare:** severity derived in the core from the supplied
  mild/full boundary (`none|mild|full`), ceilings and dose in core.
  No magic level literals or float sentinels in the core. The
  structural profile overrides (flare boundary, back-flare region) are
  Rust-core-only; flag-off Python keeps the YAML boundary and its
  fixed `low_back` back-flare semantics.
- **RIR:** typed `WorkingRir` 0–5 or `WarmUp`; numeric 6 (the old
  warm-up sentinel) is rejected at decode. Effective RIR saturates
  at 5.
- **Config:** policy constants live in YAML, fail-fast on missing
  keys, no code defaults, both paths; new keys are web-UI
  configurable with help. Load-ceiling and load-adjustment profile
  overrides reach both paths; the structural injury overrides (flare
  boundary, back-flare region) are Rust-core-only, as above.
  Athlete-profile DB settings (competition date, max session minutes,
  block start, exposure trim, settings overrides) are resolved by the
  exporter into the document — except the volume-budget keys in §2,
  which only drive the dropped stage.
- **Spinal accounting:** both use the scaled set/intensity unit
  (issue #105 item 2, fixed in #106); the earlier flat per-exposure
  Rust unit is gone.

### Session choice (issue #157 B2/B3)

The core chooses the session flag-on; the programme forecast still uses the Python
scheduler in both modes. `tests/test_rust_schedule.py` compares the two. One known
difference: when the bench alternation lands on a blocked bench session and the other
is trainable, the core takes the trainable one and Python keeps the blocked one, so
the forecast can name a different bench session.

A cannot-do rating vetoes the exercise on both paths (owner decision 2027-01-01).

### Accessory-only sessions (issue #157 B1)

The core picks the same slots as Python, then fills them with its accessory fill rule
(owner decision 2027-01-01), so set counts can differ: power slots are not padded, the
fill stops at the volume, MRV and spinal caps, and an under-MEV set counts toward the
time target instead of landing on top of it.

## 4. What to expect when enabling the flag

- Accessory choices will differ (search shape and hierarchy detail, not
  the dwell draw — seed semantics and candidate draws are aligned);
  mains and loads
  should look sane, loads ~5% lighter (reps-low).
- Bench-type sessions can be infeasible on both resolvers while a
  shoulder flare empties the pool — that is correct behaviour.
- Volume-budget profile settings will have no effect; under-MEV,
  band preference and trims do the within-session volume work.
- The structural injury profile overrides (flare boundary, back-flare
  region) affect the Rust resolver only; with the flag off, Python
  keeps the YAML boundary and its fixed `low_back` semantics.
- Velocity targets: flag-on the core chooses the targets for each item,
  flag-off Python does (issue #157 C1). Both follow the same rules and
  compared identical over the test corpus. The exclusion list is the
  `vbt.unreliable_exercises` setting for both.
- Verdict and figures: flag-on the core states them, flag-off Python
  computes them (issue #157 C2/C4). They compared identical over the
  test corpus and 858 randomised builds, with two differences by
  design. The load-stack report names "injury ceiling" and "per-lift
  adjustment" flag-on; flag-off never matches those two references
  (they carry a value) and omits the names. An edited item's summary
  intensity is refreshed flag-on; flag-off keeps the old figure.
- Item provenance: flag-on items are built from the core's candidate
  facts (issue #157 C3). Items matched the Python builder's over the
  test corpus and randomised builds. A swapped or added item now also
  carries its e1RM reference and notes, as a generated one does.
- Any Rust failure fails the prescribe. Turning the flag off is the
  way back; there is no silent Python fallback (owner decision
  2026-12-27, #105 item 3c.4). The weekly volume drop is not applied
  flag-on (owner decision 2027-01-01, #157 B5): the build proceeds
  normally, `notes.drop` records it and no drop confirmation is asked.
  Flag-off keeps the drop. No capability matrix/preflight will be built
  (item 3d accepted); Python-only profile settings are labelled in
  the web UI instead (PR #109).

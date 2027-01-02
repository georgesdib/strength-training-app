# Dwell — exposure-based preference with probabilistic exploration

**Status:** canonical model for resolver exercise selection: exposure-based preference with
seeded probabilistic exploration (DEC-RESOLVER-15, DEC-RESOLVER-52; issue #113 stage 3).
**Code:** strength_coach/features/dwell.py, strength_coach/prescribe/seed.py,
strength_coach/prescribe/generator.py, rust/resolver-core/src/dwell.rs.
**Settings:** Settings -> Resolver and Settings profile (group Resolver); committed defaults are in `config/settings-defaults.v1.yaml`.
**Canonical pipeline:** [RESOLVER-ALGORITHM.md](RESOLVER-ALGORITHM.md).
**Supersedes:** the deterministic seven-session rotation schedule of DEC-RESOLVER-02.

**Resolver wiring status (2026-12-29, issue #113 stage 3).** Candidate ordering is
algorithm-owned and seeded on both resolver paths; no configuration, collection order or
catalogue order ranks candidates. The cap, structural class and seeded weighted draw are live
in both resolver paths. The production
pool order is the pre-build dwell layer's only output: it orders candidates for the beam/search
but does not choose the winner, and the evaluator remains authoritative. The draw never moves
a candidate across a structural pattern class; the last choice is folded into the weighting
rather than removed, so coverage and the all-at-cap fallback survive. The last-choice lookup
uses the most recent working date per exercise from `clean_set`, which stays stable when a
minimum-session shape renumbers or omits slots. Both paths also read the same mutable
`exercise_dwell_state` counter for the dwell count: imported history and manual counter edits
behave the same way on each. The older `generator._score` weighted-dwell
path remains only for the reference generator and is not production resolver behaviour.

## 1. The problem this solves

The first resolver kept a per-slot dwell: each slot remembered its last exercise and a
counter of how many sessions of that session type in a row had used it. The slot kept the
exercise without ranking until the counter reached 7, then changed. Three things went wrong
in practice:

1. The counter was per (session type, slot). The bench lift lives in four slots
   (squat bench_support, hinge bench_main, bench_squat bench_main, bench_hinge bench_main),
   so one lift could be pinned in three families at once with three independent 7s —
   up to roughly 21 exposures before every family had rotated.
2. A prescription counted even when the athlete skipped the exercise, so the counter did
   not measure work done.
3. The counter was "sessions since the slot changed", not exposure to the lift, so the same
   lift could be re-selected by another family while the first family's clock ran.

The owner's requirement was simple: count what was actually done, across the programme, and
express the result as a preference with a reproducible element of exploration — not as a fixed
seven-exposure rotation schedule.

## 2. The model in one page

The model is best described as **exposure-based preference with probabilistic exploration**.
The score carries a preference built from completed exposures, and a seeded draw occasionally
explores an alternative. The dwell target T is a cap, not a schedule: it says when a lift has
had enough exposure in the current cycle, not that the lift must change on a fixed cadence.

There is one mutable counter per exercise. It counts completed exposures of that exercise,
not sessions of a slot.

* **Increment.** When a workout is completed, every exercise with at least one working set
  in that workout, and no earlier working set on the same date, advances its counter by 1.
  Warm-up sets do not count; imported history does not count; accessory use of the same
  exercise does count.
* **Cap.** If the increment reaches the dwell target T, the counter resets to 0. The lift
  re-enters the pool at the least attractive end of the factor, not at the cap.
* **Factor.** Every candidate carries a dwell factor

      f(c) = 1 - exp(-c / tau)

  where c is the counter and tau is the exposure scale. f(0) = 0; f rises quickly and
  saturates below 1. With the shipped tau = 0.5: f(1) = 0.86, f(2) = 0.98, f(6) = 0.99999.
* **Pool ordering (production).** Structural classes with at least one known-history
  candidate come first, then pattern name; within a class known-history candidates precede
  never-done ones (bounded-search feasibility guard), then a seeded weighted draw
  (Efraimidis–Spirakis keys `u^(1/weight)`, higher first) orders candidates only inside that
  pattern class, never moving a candidate across a pattern, never overriding eligibility or
  the cap. Weight is `exploration_floor + f(c)`; the slot's last choice keeps
  `1 - probability` of its weight. Each candidate's `u` is keyed only by
  (session seed, slot id, exercise id), so adding or removing a collection member never
  reshuffles surviving candidates and input pool order is irrelevant; canonical exercise id
  is only the final exact-tie fallback. Rank cost is the sum of the chosen options' ranks in
  the algorithm-owned ordering: a choose-one option's rank is its position in the ordered
  option list (Python uses the merged option list; Rust retains the per-alternative dwell
  rank). Rank cost is part of the evaluator's final key, so the seeded draw can change the
  winner when all higher hierarchy components tie; exact rank-cost ties use the seeded
  assignment key (§2.1).

* **Legacy generator score (tests only).** The generator's independent score still contains a
  weighted dwell term:

      weighted = sum(w_k * v_k) / sum(w_k)          over readiness, fatigue, spinal,
                                                     injury and dwell
      score    = clamp(weighted + coverage_factor * (coverage - 0.5) - redundancy)

  This path is not the production resolver; do not use it to describe live selection.
* **Exclusion.** A candidate with c >= T is removed from automatic selection. This is a
  safety net for a lowered target or an edited counter; normal completions wrap to 0, so a
  candidate is not normally at the cap. If every candidate is at or above T, the pool is
  kept and the generator picks the best remainder, with a warning.
* **Exploration.** The exploration floor keeps never-done lifts reachable in the weighted
  draw, and `resolver.dwell.probability` folds the last choice's weight by `1 - p`
  (p = 1 ranks it last in its class but retains it as a fallback). Exploration is therefore
  continuous, not an occasional demotion: an incumbent usually ranks first, a fresh lift
  sometimes does, and the weights/keys/ranks are recorded in the snapshot diagnostics.
* **No pin.** The old "keep the last choice and skip scoring" branch is gone. The dwell
  factor is a strong preference, not a lock: the current lift usually wins because its
  factor is near 1 while never-done lifts are at 0, but a lift with a much better base
  score can take over, and the exploration draw can force a change.

### 2.1 Session seed and tie-breaks

Both resolver paths share one seed model. Precedence: the UI seed override
(`rust_resolver.seed_override`, key name historical) pins a seed for debugging/replay and
wins over everything; otherwise a regeneration of the same date/type reuses the seed stored
in the latest plan's snapshot (`generated_session.seed`; the legacy `generated_session.rust.seed`
is still read); otherwise a fresh prescribe draws entropy. The seed and its source
(`override`/`stored`/`entropy`) are stored in the snapshot and metadata, included in the
Python input fingerprint (`prescription-input-v9`), and reported by previews. An
entropy-seeded build is never memoised. Tests, benchmarks and diagnostic tools pin the seed
(default 42) instead of drawing entropy; there is no global RNG.

The hash construction is mechanism, not policy, and is stated once in each implementation
(`features/dwell.py`, `rust/resolver-core/src/dwell.rs`): FNV-1a over a domain tag, the seed
as eight little-endian bytes and NUL-terminated parts, finished with the SplitMix64
finaliser. Domains are `dwell-draw-v1` (candidate draw) and `assignment-tie-v1` (final
tie-break). Final assignment comparisons keep the existing hierarchy and rank cost first
(as defined in §2); only an exact tie reaches the seeded assignment key (hash of seed +
canonical `slot=exercise` signature, smaller wins), and canonical ids only after an exact
hash tie. Choose-one options order by rank, known history, then the seeded candidate draw keyed by
group and exercise, then canonical ids. The reference generator keeps its exclusion shape for
diagnostics, with the same candidate-stable seeded draw, and uses frozen internal score
weights and its historical least-recent tie-break; no profile keys remain for those values.

## 3. Worked example (the bench)

Counters: bench_press_narrow = 3, bench_press = 0, bench_press_pause = 0. T = 7, tau = 0.5,
w_dwell = 0.10, the other weights are readiness 0.30, fatigue 0.10, spinal 0.15, injury 0.15,
coverage factor 0.15.

Assume the other components are equal at readiness 0.50, spinal 0.86, injury 1.00 and
coverage 1.00. Narrow's fatigue is 0.88 (it has recent work); bench_press has no entry in the
stress window, and after the stress fix a missing entry scores 1.00. Weights normalize over
0.80, so readiness/fatigue/spinal/injury/dwell carry 0.375/0.125/0.1875/0.1875/0.125:

    narrow:       0.1875 + 0.125*0.88 + 0.1875*0.86 + 0.1875 + 0.125*0.998
                  + 0.15*(1.00-0.50) = 0.846
    bench_press:  0.1875 + 0.125*1.00 + 0.1875*0.86 + 0.1875 + 0.125*0.000
                  + 0.15*(1.00-0.50) = 0.736

Narrow wins because it is in its cycle; that is the intended stickiness. After the counter
reaches the cap (T = 7) it wraps to 0, narrow drops to 0.721 (same formula, dwell term 0) and
bench_press's higher fatigue component wins. The next completion sets bench_press to 1 and it
becomes the incumbent.

In the seeded draw narrow's weight is about `0.1 + f(3)` folded by `1 - p`, against
`0.1 + f(0)` for the fresh lifts, so narrow usually ranks first but a fresh lift can draw
ahead. If the alternative is not done, its counter stays 0 and the next session can return
to narrow — exploration only sticks when it is performed.

**Lowering the target.** If T is changed from 7 to 4 while narrow is at 5, the save path runs
a reconcile pass: every counter at or above 4 resets to 0. Without that pass a lowered target
would strand the lift outside automatic selection until its next completion.

**Everything at the cap.** If all candidates are at or above T (only possible after a target
change or a manual edit), the pool is kept and the best-scoring candidate is used; the
completion then resets that counter.

## 4. Parameters

| Profile key | Default | Range | Effect |
|---|---|---|---|
| resolver.dwell.target | 7 | 1-52 | Completed exposures in one cycle. The counter wraps to 0 at this value. |
| resolver.dwell.tau | 0.5 | 0.05-10 | Scale in f(c) = 1 - exp(-c / tau). Larger values make the counter matter for longer; 0.5 makes the factor nearly a step at c = 1. |
| resolver.dwell.probability | 0.10 | 0-1 | Last-choice fold: the last choice keeps 1 - p of its draw weight. 0 = no fold; 1 = ranks last in its class but stays reachable. |
| resolver.dwell.exploration_floor | 0.10 | 0-1 | Draw weight floor: weight = floor + f(c), both resolver paths. Distinct from probability. |
| rust_resolver.seed_override | -1 | -1 or 0..2^53-1 | Session seed pin for both paths (key name historical). -1 = entropy per fresh prescribe, stored and reused on regeneration. |

The reference generator's former score weights, coverage weights and `resolver.tie_break` are not profile settings: the test-only reference path uses frozen internal values.

## 4.1 Fixed-history ordering comparison

`python -m strength_coach.prescribe.dwell_ab` runs one synthetic squat history through
cap-only, cap plus seeded draw, cap plus seeded draw plus bounded factor, and the rejected
pure-factor reference at a pinned seed (`--seed`, default 42). It records the pool order and
the resolver's selected exercise with the same feasibility, band, volume and time gates. The
production default remains the full layer; the pure-factor reference is never selectable.

## 5. Counter storage and audit

exercise_dwell_state is one mutable row per exercise (exercise_id, done_count, updated_at).
It is deliberately mutable, unlike the append-only prescription and workout tables: it is a
cycle state, not a record. updated_at is the audit marker for the last change. Migration 0072
creates it empty, so every exercise starts at 0 (a one-time reset; the dwell is a cycle
state, and historical done dates have no defined cycle anchor).

The two write paths are:

1. workout completion, inside the completion transaction, after clean_set is materialised.
   It runs once per completed workout; a retry returns early on the completed status.
2. settings_profile.save when resolver.dwell.target changes, and the Settings -> Resolver
   dwell counters panel (one explicit override per exercise; setting a value does not change
   suitability, so it is not the way to stop prescribing a lift).

The resolver only reads the table.

## 6. Why the earlier shapes were rejected

* **Anchored window ("exposures since the slot adopted the lift")** — has no single anchor
  when the same exercise is used in several slots, and hides the cross-role exposure the
  owner wanted counted.
* **Fixed lookback window ("done in the last 28 days")** — maximum count equals frequency x
  window. A weekly accessory can never reach 7 in 28 days, so it never rotates; and a lift
  returning from a break is immediately over the cap.
* **Per-slot counters** — the multiplication problem of section 1.
* **Naive factor (T - c) / T** — falls as the lift is used, so it pushes the incumbent out
  every session (round-robin) and makes a reset lift maximally attractive.
* **Flat factor (0 at 0, exactly 1 above 0)** — correct stickiness but the counter value
  between 1 and T-1 does nothing. The exponential keeps a small, explainable gradient.
* **Reset at the cap only** — with no decay or second state the reset lift bounces straight
  back. Wrapping to 0 at completion makes it unattractive instead.
* **Global "consecutive streak"** — families using different lifts reset each other every
  session, producing churn. The model counts occurrences, not runs.

## 7. Assumptions and limits

* tau = 0.5 and w_dwell = 0.10 are starting assumptions, not evidence-derived optima. They
  are profile settings precisely so they can be tuned after the model is evaluated
  (ASSUMPTION-31).
* With tau = 0.5 the factor is close to a step: the only large contrast is 0 versus >= 1.
  Increase tau only if the counter is meant to matter inside a cycle.
* A skipped exercise never advances its counter. That is intentional (the dwell measures done
  work), but it means a deliberate skip freezes that lift's cycle.
* Accessory use counts the same as a main-slot use. If that proves too strong, the next change
  is a per-role weight, not a return to per-slot counters.
* One session seed per prescription, shared by every slot and both resolver paths. The draw
  is reproducible from the stored seed but not secret; it is not a privacy mechanism.
* The cap excludes a lift from automatic selection, not from manual substitution. Suitability
  (will_do = 0) remains the way to say "never prescribe this".

## 8. How to configure and verify

Settings -> Resolver, or the Resolver group in Settings profile. A save appends a profile
version; a target change also reconciles the counters in the same transaction. The current
counters and target are in Settings -> Resolver -> Dwell counters. The seed override lives in
Settings -> Rust resolver (historical grouping; it pins both paths). A preview reports the
chosen candidate, its candidate pool and the seed/seed source; the snapshot records the full
per-slot dwell ordering (weight, draw key, last-choice flag, rank).

Rollback: revert the resolver code and drop exercise_dwell_state.

## Related

- **Algorithm:** [RESOLVER-ALGORITHM.md](RESOLVER-ALGORITHM.md) — every selection step, with the score formulas.
- **Session templates:** [SESSION-TEMPLATES.md](../../guides/SESSION-TEMPLATES.md) — where slots and their collections live.
- **Workout generation:** [WORKOUT-GENERATION.md](WORKOUT-GENERATION.md) — the pipeline that calls the resolver.
- **Exercise variants:** [EXERCISE-VARIANTS.md](../features/EXERCISE-VARIANTS.md) — how the catalogue feeds the pools.
- **Decisions:** [DECISIONS.md](../decisions/DECISIONS.md) — DEC-RESOLVER-15, DEC-RESOLVER-52
  (seeded ordering) and the superseded DEC-RESOLVER-02.
- **Open questions:** [OPEN-QUESTIONS.md](../reference/OPEN-QUESTIONS.md) — exposure preference and exploration questions.
- **Roadmap:** [ROADMAP.md](../../../ROADMAP.md) — resolver implementation status.

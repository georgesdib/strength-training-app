# MINIMUM EFFECTIVE SESSION — MOD-MIN-001

**Status:** implemented 2026-10-23; resolver-compatible shaping added 2026-11-04.
**Nature:** user-selected volume fallback. The fixed-template path removes only accessory work;
the resolver path chooses a minimum-compatible shape before assignment. Explicit accessories-only
mode may omit the main lifts and is labelled accordingly.

---

## 1. Why this exists

Some days cannot fit the planned session. The safe response is not to invent a new load or
silently delete training. It is to offer a smaller **volume** version of the same session,
with the same load and RIR, and label it clearly.

The evidence supports low-volume training maintaining strength better than it builds it. It
does not define a universal minimum dose for this athlete. This is a coaching heuristic, not a
validated dose.

## 2. User flow

UI:

```text
Prescribe → tick Minimum session → the 30/45/60 target and deeper-tier options appear (hidden while unticked)
→ optional “also reduce main lifts” (deeper tier)
→ optional “Accessories only” (explicitly omits main lifts; no top set)
→ build
```

CLI:

```bash
strength-coach run --date 2026-10-23 --minimum-session --target-minutes 45
strength-coach run --date 2026-10-23 --minimum-session --target-minutes 30 \
  --minimum-include-main
```

It is never automatic and is not selected from the calendar.

## 3. Reduction order

```text
1. automatic modifiers (continuity, deload, volume cap, injury ceiling)
2. minimum-session tier
3. warm-up attachment
4. final validation
```

Default tier (owner decision, 2026-12-30 — exercises before
round-robin set thinning, on both resolver paths):

1. trim sets exercise by exercise from the end of the template
   backwards: concentrate the cut on one non-essential exercise
   at a time, one set at a time, to zero — when the exercise is
   gone — then repeat with the next exercise;
2. stop as soon as the target is met, which may leave the
   exercise being trimmed with fewer sets; earlier exercises
   keep their planned dose instead of every exercise being
   thinned to the floor;
3. the accessory floor (`accessory_floor_sets`) bounds only the
   last remaining item, so a minimum session is never trimmed
   to empty;
4. preserve every essential/main-lift item and all warm-up sets.

Deeper explicit tier (`--minimum-include-main` / UI checkbox):

5. reduce essential/main-lift sets to the configured floor (default 2);
6. never remove an essential item.

Loads and RIR targets are copied unchanged. Rep ranges are unchanged.

### Resolver-compatible shape

When the resolver is enabled, minimum session is a **pre-assignment shape** rather than a
post-selection deletion:

1. retain the essential main/support slots;
2. add optional accessory slots in least-trained-pattern order while the planning estimate fits;
3. resize only sets (main floor when “also reduce main lifts” is ticked; accessory sets keep
their planned count up to `accessory_max_sets`);
4. for accessory-only, add accessory sets deterministically while the target fits and the cap
   permits;
5. freeze that shape, then let the resolver choose exercises inside it;
6. never remove an assigned exercise after the resolver search;
7. apply the final `accessory_max_sets` cap. With the Rust resolver on, the core caps straight
   after the under-MEV top-up and before any reduction (issue #155); with it off, Python caps
   after volume/top-up modifiers and the injury ceiling, before validation.

The operation is deterministic and cites `MOD-MIN-001`. Optional patterns are ordered by
last-trained date within `pattern_history_days` (default 84); ties keep template order. Required
patterns are filtered from the **eligible candidate patterns** of the retained slots, not from a
slot's template-default exercise. A required pattern no eligible candidate can cover — including
one the template structurally contains but every covering candidate is ineligible — is dropped
and recorded in `omitted_required_patterns`; a required pattern the template cannot structurally
cover still errors. Assignment still has to cover each retained required pattern with a distinct
slot. If floors prevent reaching the target, the result is `partial`; the shape is still shown
and remains executable.

**Accessories only** is an explicit separate mode. It omits the main and secondary lifts, keeps
only accessory slots, and is not a normal main-lift session. A requested top set is reported
as not applicable rather than silently dropped. It requires an explicit session type (not
`auto`).

Selecting the **Accessory only** session type, or enabling “Accessories only” on a normal
type, produces the same effective `accessory` session. Its type has no catalogue template, so
the weekly volume budget and compensation do not reshape it: the minimum-session rules own its
volume, and the budget stays disabled for the build. Its pool is drawn from non-essential
slots across all four templates, deduplicated by exercise and pattern; power work is optional
and ranked last. A pattern is retained at most once. Accessory slots are capped by
`accessory_max_sets` (default 4). The shape adds accessory sets only while the target fits; a
final pass re-applies the cap after volume and top-up modifiers, so later modifiers
may trim but cannot leave an accessory above the cap. Selecting the `accessory` session type
**always** enables the time-shaped accessory mode, even when the “Minimum session” box is not
ticked. Without a minimum target, the session uses the required
`athlete_profile.max_session_minutes`; a missing/NULL value fails the build. The explicit
30/45/60 minimum target overrides it for that build, and the automatic MOD-TIME-001 fit then
enforces the profile ceiling if it is lower. A profile target of 30 minutes therefore produces a
30-minute accessory session without a hidden separate default. The target is a fill/cap goal, and the
final estimate may be under it when volume limits remove sets. A set removed by a safety
modifier is not directly re-added by the time fit, though the separate under-MEV progression may
still top up another eligible accessory.

After MOD-MIN-001 and deload, the automatic **MOD-TIME-001** fit enforces the required profile
maximum: accessory sets/exercises first, then essential/main-lift sets down to 2. It never removes
a main lift and can trim further than the explicit minimum tier; see
[SESSION-TIME.md](SESSION-TIME.md).

### Modified minimum session (2026-12-05)

An explicit minimum session may also omit a slot the athlete can no longer do. When the
resolver finds **no eligible candidate** for a slot (for example an active upper-body injury
excluding every bench-support lift), that slot and its required pattern are dropped instead of
making the whole session family unavailable. This applies only when the athlete explicitly
requested a minimum session; the automatic scheduler never does it.

- The main lift is never dropped from a normal session. If the main slot has no candidate,
  the build does not fail: it issues an **accessory-only** plan (below).
- The omission is recorded in the prescription's `minimum_session` note as `modification`
  (`applied`, `label`, `cause`), `omitted_slots: [{slot, cause, reason, excluded}]` and
  `omitted_required_patterns`. The same facts are mirrored at the top level: `injury_modified`
  only when an active injury link caused an omission, otherwise `modified_session`.
- Loads, RIR and the retained slots are unchanged; only the blocked slot is removed.
- The athlete still chooses the session type explicitly (for example squat) and sees the
  modified plan before starting.

The same omission also applies without the minimum-session tick when the athlete makes an
**automatic** session request: if the chosen family's main lift is eligible, the scheduler
selects it and the resolver drops only the blocked slots, keeping full sets. The plan carries
the same modification note, named `injury_modified` only when an active injury is the cause and
`modified_session` otherwise. A hard constraint, a permitted-pattern limit, an unrated/can-do
policy or a will-do/feels-bad preference keeps its own neutral label: an empty candidate pool is
not by itself evidence of an injury.

When **no main lift at all** is eligible, the build falls back to the existing `accessory`
identity with the effective minimum-session target (requested minimum target, else the smallest
configured minimum target, capped by `athlete_profile.max_session_minutes`; 30 minutes at the
current config) instead of returning a dead end (`DEC-RESOLVER-41`). The plan has
no main lift, carries `injury_modified.fallback: accessory_only`, names the requested session,
the blocked main pattern and the active regions, and adds a warning. The automatic scheduler, the iOS worker and the CLI use
the same fallback when no session type is available. Other resolver failures
still raise; no main lift is restored or substituted.

With the flagged Rust prescriber the rescue instead happens inside the requested template and
keeps the requested `session_type`; `rust/README.md` and
[`RUST-RESOLVER-AS-IMPLEMENTED.md`](RUST-RESOLVER-AS-IMPLEMENTED.md) §6.2 own that shape. The
effective target rule is the same. An explicitly requested
accessory-only session is likewise supported flag-on (schema
v24): the adapter shapes it with the same pre-assignment shape
above and the Rust core resolves the shaped slots under the
typed `accessories_only` request, omitting slots whose pools
are emptied and trimming exercise-by-exercise if the winner
exceeds the target; the note merges shape provenance with the
core trim outcome.

## 4. Time estimate

The target is checked against an explicit planning estimate:

```text
sets × (30 s set + rest_s) + warm-up sets × 30 s
```

The seconds are config (`config/minimum-session.v1.yaml`). This is **not** a measured session
length and is not a fatigue model. The pre-assignment shape uses the template's rest values; the
final resolved prescription can differ by candidate-specific rest and warm-up attachments. The
final note therefore recomputes the estimate from the resolved items and marks the result
`partial` if it exceeds the target. A partial result is labelled `partial` when the floors are
reached before the target.

Because the target is judged against an estimate, the **ended-workout screen shows all three
numbers**: target, estimate (recomputed from the plan as it stands) and measured duration
(`DEC-MIN-02`, `LIM-47`). The estimate ignores transitions and idle time; the measured value is
the clock. Nothing in the prescription changes.

## 5. Safety and refusal

`MOD-MIN-001` is not applied when:

- any item has no executable load;
- the prescription already fails validation;
- a stored hard constraint vetoes an exercise.

In those cases the prescription is unchanged and the note says why. The mode can only remove
work; it cannot bypass an injury ceiling, deload, MRV cap or constraint.

It is **not** provided when the session is already under the target. That status is
`already_short`, with no set changes.

## 6. Provenance

Changed items cite:

```text
MOD-MIN-001
```

`Prescription.notes.minimum_session` records:

- requested;
- applied;
- status: `applied`, `partial`, `already_short` or `unavailable`;
- target minutes;
- deep-tier flag;
- estimated before/after minutes;
- removed sets and exercises.

The UI start-workout path persists the prescription, item provenance and workout in one
transaction. The frozen workout plan therefore records the reduced volume, and the workout
comparison shows planned versus actual sets.

## 7. What it does not do

- no load reduction;
- no RIR increase;
- no exercise substitution;
- no automatic use;
- no change to session type;
- no new fatigue model;
- no guarantee that a 30/45/60-minute estimate is the true duration;
- no separate outcome claim from a single minimum session.

## 8. Interaction rules

- The minimum tier reduces from the current prescription and stops at the floors; it does not
  remove the same set twice.
- A deload may already have reduced sets. The minimum tier can only reduce further to the
  floors, never below them, and never touches load.
- The MRV cap and constraints are applied before the final validation.
- The primary/main-lift pattern is preserved in both tiers; the deeper tier changes set count,
  not the lift.

## 9. Files

- `config/minimum-session.v1.yaml`
- `strength_coach/prescribe/minimum_session.py`
- `strength_coach/prescribe/engine.py`
- `strength_coach/features/prescription_provenance.py`
- `strength_coach/web/server.py`, `strength_coach/web/static/app.js`, `index.html`
- `strength_coach/cli.py`
- `tests/test_minimum_session.py`, `tests/test_prescribe.py`, `tests/test_web.py`

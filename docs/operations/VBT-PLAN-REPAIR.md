# VBT plan repair: backfilling missing per-rep targets

**Status:** maintainer procedure. A repair is an audited, owner-approved exception to the
frozen-plan rule; it is not part of normal prescription or analysis.

A workout plan freezes its VBT target into `workout_session.plan_json` at start. Before
`DEC-VBT-11`, a prescription with a rep range froze only the target at the first prescribed
rep count: a 3–5 prescription carried a rep-3 target and no rep-4 or rep-5 entry. A 5-rep set
then reported `rep_mismatch` even when the calibration had measured rep 5. Recomputing the
analysis later cannot invent the missing target, because the frozen plan is the authority for
what was issued.

A repair adds those missing entries to one frozen plan. It changes **no set, load, RIR or
prescription**; it recomputes the target that the corrected code would have frozen, records
where it came from, and leaves an audit trail.

## 1. When a repair is allowed

All of the following must hold:

- the workout is completed and the item carries the structured `vbt` object (not a legacy
  `velocity_target`), or it is a rep-range item frozen before `DEC-VBT-16` that received no
  target at all because its lowest prescribed rep count had none;
- the item has a rep range (`reps_high > reps_low`) and is missing a `per_rep` entry for a
  rep count the prescription allowed, or (for a pre-`DEC-VBT-16` plan) is missing the whole
  `vbt` object;
- the calibration **as of the plan date** resolves a target at that rep count or, for the
  missing primary, at the lowest allowed rep count that resolves;
- the owner has asked for the repair.

Do not repair a plan to change a prescription, a load, a set count or a target that was
already issued. Do not use today's calibration: it includes the sets being judged and would
make the comparison in-sample.

## 2. Source of truth for the backfill

Recompute from clean sets strictly before the workout. For a workout on day `D`, use
`History.load(conn, end = D - 1 day)`; if the plan was generated and the workout started the
same day, the pre-workout history is the same frame. Run the normal
`vbt_calibration.calibrate` ladder and `lookup(exercise_id, rep)`, then evaluate the target
with the prescription item's load and RIR via `_target_values` / `_rep_targets`. Those are
the same functions the prescription engine uses at issuance. For a plan generated after
`DEC-VBT-14`, use `vbt_calibration.calibrate_recent(pre_workout_sets, for_date)` so the
repair reproduces the recency window and fallback that were active, not the full-history frame.

Use the workout date as `for_date` for `_persist_calibration`. The calibration id is
deterministic from the target and that date, so a repaired plan cites the same kind of id a
plan-time issuance would have produced. The calibration rows are append-only; never update or
delete one.

## 3. Procedure

1. **Back up the database.** Use the SQLite backup API (not a plain copy while WAL is active)
   to write a full database under `backups/`, which is git-ignored. Verify the file size and
   that it opens.
2. **Dry run.** List each item's missing rep counts, whether a target resolves, and the
   target value/band/provenance. Save the preview. Confirm the gaps are only the intended
   ones.
3. **Apply in one transaction.** Open with `isolation_level=None`, run
   `BEGIN IMMEDIATE`, load `plan_json`, recompute the pre-workout calibration, and call the
   attachment ladder for each gapped item. For an item that already has a target, merge the
   missing entries into `vbt.per_rep`; for a pre-`DEC-VBT-16` item with no target at all,
   freeze the lowest resolved target as the primary and set `velocity_target`, `vbt_basis` and
   `vbt` as the corrected code would (`DEC-VBT-16`). Persist the append-only calibration rows
   for every added target, add `notes.vbt_backfill`, and update `plan_json`. Commit once. Roll
   back on any error.
4. **Backfill the median band when the plan predates DEC-VBT-13.** Copy `median_mps`,
   `median_low_mps` and `median_high_mps` from the `vbt_calibration` row named by each
   target's `calibration_id`, and record `notes.vbt_median_backfill` with the timestamp and
   affected calibration ids. This is a read of the append-only row; do not create a new
   calibration row for it. Also freeze the analysis policy (`vbt.policy`) from the settings
   profile in force at the plan date, and record `notes.vbt_policy_backfill` (`DEC-VBT-15`).
5. **Verify.**
   - The plan reparses.
   - The new `per_rep` entries are present with their calibration ids.
   - Re-running the analysis resolves the set at the new rep count and reports the expected
     new reasons.
   - Strip `per_rep`, the median fields, any added primary `vbt`/`velocity_target`/`vbt_basis`
     and the backfill notes from the updated plan and compare it to the backup: it must be
     byte-identical. Nothing else changed.
   - Run the VBT tests.

## 4. Audit record

The plan's `notes.vbt_backfill` block records: `performed_at`, `workout_id`, the
pre-workout `cutoff`, the rule (`DEC-VBT-11`, or `DEC-VBT-16` when the missing target was the
range's primary), the reason, the affected items and rep counts, the appended calibration ids,
the tool/operator label and the pre-repair plan hash.
A median-field backfill records `notes.vbt_median_backfill` with the same timestamp, the
calibration ids it read and the pre-repair plan hash. Keep the full backup, the dry-run
preview and the result summary under `backups/` (ignored) for the life of the database.
Never commit them: they contain real training data.

## 5. What a repair cannot fix

- **A rep count with no calibration target.** It stays `rep_mismatch`; the repair must not
  invent a median or borrow another rep count's line.
- **A load far outside the fitted range.** A load up to 10 % beyond the range is a bounded
  extrapolation, and 10–25 % may use the frozen median band; beyond that, or with no median
  band, the set stays `load_outside_fitted_range`. A repair can backfill the median band from
  the calibration row named by the target's `calibration_id`. See
  [VBT-LOAD-VELOCITY.md](../technical/features/VBT-LOAD-VELOCITY.md) for interpolation versus extrapolation.
- **RIR 5 or higher, RIR below the target band, or a flat-median target.** These remain
  outside comparability (`DEC-VBT-12`).
- **A legacy plan without coefficients, or an imported session with no plan.** There is
  nothing frozen to amend.
- **The prescription itself.** A repair never changes sets, loads, RIR targets or exercise
  selection.

## 6. Worked example (synthetic)

A completed 3–5 rep plan at 100 kg has only a rep-3 target. The calibration computed from
history before the workout has a rep-5 line with a fitted load range of 80–120 kg and a
target of 0.50 m/s at the prescribed load and RIR. A dry run proposes one rep-5 entry; nothing
is proposed for rep 4 because no rep-4 target resolves.

After the repair:

- a 110 kg × 5 set at RIR 4 is inside the fitted load range and is compared through the
  rep-5 line;
- a 130 kg × 5 set is 10 kg past the 120 kg boundary, inside the 10 % zone: it is comparable
  with a widened band and labelled `line_extrapolated`;
- a 150 kg × 5 set is beyond the zone but inside the 25 % median-fallback zone, so it uses the
  frozen rep-count median band and is labelled `median_fallback`;
- a 110 kg × 5 set at RIR 5 is excluded as an RIR-5 extrapolation.

The plan's sets, loads and prescription are unchanged.

## 7. Going forward

New plans need no repair. The prescription engine freezes a target for every allowed rep count
that the calibration resolves (`_rep_targets`, `DEC-VBT-11`), and the per-set comparison
uses the entry for the reps actually used. A rep count that still lacks calibration gets no
entry and remains `rep_mismatch`; a load outside a line's fitted range follows the bounded
extrapolation and median-fallback rules. See [VBT-CALIBRATION.md](../technical/features/VBT-CALIBRATION.md) and
[VBT-LOAD-VELOCITY.md](../technical/features/VBT-LOAD-VELOCITY.md).

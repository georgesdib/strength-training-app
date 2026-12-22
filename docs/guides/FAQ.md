# FAQ — owner behaviour questions

This page is the maintained list of the owner's questions about how the app behaves and the
answers established from the code, tests and canonical documentation. It is a living record:
add new questions as they are asked and keep old entries even when an answer changes.

## Questions

| Date | Question |
| --- | --- |
| 2026-12-21 | Does the type/reason of a declared break (holiday, deload, test, other) change any behaviour? |

### Does the type/reason of a declared break change any behaviour? (2026-12-21)

**No.** The reason is a validated label for the record and display, not a policy switch. Two
non-cancelled breaks with the same dates behave identically whatever their reason.

- `holiday`, `deload`, `test` and `other` are validated when a break is recorded, stored as
  metadata, shown in the CLI/web UI, and copied onto the cancellation row. No reducer or
  training calculation branches on the reason.
- Every behavioural effect is driven only by the break's dates and whether it is cancelled:
  - its ISO weeks are removed from the trained-week count, so the DUP cycle and erector ramp
    do not advance (`rules/context.py::_trained_week_index`, `prescribe/store_view.py`);
  - an active break suppresses the scheduled deload and restarts that clock after it ends
    (`features/deload.py::scheduled_reason`);
  - an acute:chronic window overlapping a break abstains with `break_in_window`
    (`features/exposure.py`);
  - the daily 02:00 iOS pre-generation skips a pairing when today is covered by an active
    break (`web/plan_requests.py::ensure_todays_plans`);
  - weekly review and intelligence context receive the reason as descriptive context only.
- Declaring a `deload` break does not itself apply a deload prescription, and declaring a
  `test` break does not schedule a test; those are labels on the declared time off.
- The authoritative description is [CONTINUITY.md](../technical/readiness/CONTINUITY.md); the
  record and validation live in `strength_coach/features/breaks.py` (migration
  `0035_declared_break.sql`).

## Maintaining this FAQ

Whenever the owner asks a behavioural question in a session, add the date and question to the
table above and add or update the dated answer below it. Cite the code path, test or canonical
document the answer is based on. Do not delete older questions; if an answer changes, update
it in place and note the date and reason for the change.

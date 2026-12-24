# FAQ — owner behaviour questions

This page is the maintained list of the owner's questions about how the app behaves and the
answers established from the code, tests and canonical documentation. It is a living record:
add new questions as they are asked and keep old entries even when an answer changes.

## Questions

| Date | Question |
| --- | --- |
| 2026-12-21 | Does the type/reason of a declared break (holiday, deload, test, other) change any behaviour? |
| 2026-12-24 | When a workout is generated for iOS, why does it not appear in the web UI? Is it a different generation path? |
| 2026-12-24 | Why is `erector_extension` untargeted in volume? |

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

### When a workout is generated for iOS, why does it not appear in the web UI? (2026-12-24)

**The request/issuance path is different, but the prescription engine is shared.** A generated
iOS plan is an *issued plan*, not yet a stored prescription or a workout.

- **iOS path:** the 02:00 pre-generation (`web/plan_requests.py::ensure_todays_plans`) or
  `POST /api/ios/v1/prescriptions` queues a row in `ios_issued_plan`. The worker
  (`web/ios_plan_worker.py::build_plan`) calls the shared `build_prescription` and writes the
  serialized plan to `ios_issued_plan.plan_json`. The plan is served only by
  `GET /api/ios/v1/plans/current` (`web/server.py::_ios_plan_payload`). At that point no
  `prescription` or `workout_session` row exists.
- **Web path:** the Prescribe form calls `POST /api/prescribe/jobs`
  (`web/static/app.js::requestPrescription`), which runs `web/server.py::_prescribe` through the
  same `build_prescription` and returns the plan to the browser. The browser keeps that result
  and, when Start is clicked, posts it to `POST /api/workout/start`
  (`web/static/workout.js::postWorkoutStart`). The web overview and history read the shared
  workout/prescription tables and never query `ios_issued_plan`, so an unstarted iOS plan is
  not shown there.
- The web start route does inspect `ios_issued_plan` for one reason only: if a phone plan is
  pending for today, it returns a confirmable 409 `plan_pending_for_phone` instead of silently
  starting a second session (`web/server.py::_workout_start`).
- Once the iOS plan is started, `web/server.py::_ios_start` stores the plan as a prescription
  (`prescribe/persistence.py::store_plan`) and calls `workout.start`
  (`workout.py::start`), creating the shared workout row and consuming the issued plan. From
  then on the workout is visible through the same web workout/history views as a web-started
  workout.
- So: different issuance and storage path for an unstarted iOS plan, same deterministic
  prescription builder, and shared workout records after start.

### Why is `erector_extension` untargeted in volume? (2026-12-24)

**Because direct erector work deliberately has no MEV/MAV/MRV landmark.** `untargeted` in the
volume ledger means the row's landmark group has no configured target, not that its sets are
missing or that it is absent from the weekly budget.

- `features/volume.py::volume_target_key` leaves `erector_extension` under its own key, and
  `config/volume.v1.yaml` has no `erector_extension` entry under `landmarks`. The ledger
  therefore reports `target: null`, `mev: null`, `mrv: null` and status `untargeted`.
- Direct erector work is dosed by `PRG-EREC-001` and capped by `PRG-SPINE-001`, not by
  MEV/MRV, and it must not be counted as hinge volume (DEC-BACKEXT-02 / DEC-VOLUME-05).
- The weekly budget still carries `erector_extension: 3` as a fixed template dose: it counts
  toward the weekly total and session cap, but the budget never trims or tops it up.
- Live check on 2026-12-24: total 6 sets, average 1.5, status `untargeted`; documented in
  [VOLUME-MANAGEMENT.md](../technical/methodology/VOLUME-MANAGEMENT.md) and pinned by
  `tests/test_volume.py::test_erector_work_is_not_hinge_volume`.

## Maintaining this FAQ

Whenever the owner asks a behavioural question in a session, add the date and question to the
table above and add or update the dated answer below it. Cite the code path, test or canonical
document the answer is based on. Do not delete older questions; if an answer changes, update
it in place and note the date and reason for the change.

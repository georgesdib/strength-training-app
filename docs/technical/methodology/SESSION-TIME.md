# SESSION TIME — required maximum and MOD-TIME-001

**Status:** implemented 2026-11-28. Replaces the two previous 90-minute fallbacks.

The athlete must set a positive **Max session minutes** in Athlete → Profile. There is no
default ceiling and no fallback. A missing profile, a NULL version, or a non-positive value
fails every time-dependent prescription build with a clear error. Existing stored plans and
history are unchanged; new builds use the profile version in force for their date.

## 1. What the target is

- The target is the profile value at the build date.
- It is a planning ceiling, not a measured duration. The estimate excludes transitions and idle
  time; LIM-47 still applies.
- The same target is used by Workflow previews, resolver builds, Programme forecasts, iOS plan
  requests, the Prescribe Volume panel and CLI builds.

## 2. Automatic fit (MOD-TIME-001)

The engine estimates the final session from sets, rest and warm-up sets, then fits it in this
order:

1. reduce non-essential accessory sets from the end, one set at a time, to a floor of 1;
2. if still over, remove non-essential accessory exercises from the end, never removing the
   last remaining item;
3. if still over, reduce essential/main-lift sets from the end, one set at a time, to a floor
   of 2; the exercise itself is never removed;
4. if still over at the floors, mark the prescription **partial**.

Load, RIR, rep range, rest and exercise identity never change. The fit only removes or reduces
work. Each trimmed item cites MOD-TIME-001.

The fit runs after minimum session and deload, and before top-set/back-off group resize. The
existing resize normalises the groups to the fitted set count.

## 3. Related modes

- Minimum session (MOD-MIN-001) is still an explicit user request for a 30/45/60-minute
  session. It runs first. Time fit then enforces the profile ceiling if it is lower; time fit
  never adds work.
- Accessory-only sessions have no essential phase; the fit leaves at least one item and reports
  partial if the target is still exceeded.
- A hard constraint veto or a non-executable load stops the fit; the existing issue remains.
- Resolver candidate evaluation uses the same engine, so candidates are fitted before scoring.
  The final winner is already fitted; a partial fit keeps the existing time penalty.

## 4. Failure and display

- Missing/NULL target: a field-specific 400 from the web, a
  max_session_minutes_required error from the iOS plan worker, and a non-zero CLI result.
- Workflow shows a blocker and disables Build until Athlete → Profile has a value.
- The preview shows target and estimate plus a time-fit box; the ended-workout summary and CLI
  show the fit outcome.
- History, Progress and other non-time-dependent views continue to work without a target.

## 5. Non-goals

No measured-duration learning, no load/RIR/rest/rep changes, no automatic main-lift removal,
no solver hard constraint, and no database migration. The profile column stays nullable for
legacy rows; the application requirement is enforced at build time.

## Related

**Decisions:** [DECISIONS.md](../decisions/DECISIONS.md) (DEC-TIME-01). **Open questions:** none for this
pass; a measured-duration calibration remains future work. **Roadmap:**
[ROADMAP.md](../../../ROADMAP.md).

- [MINIMUM-SESSION.md](MINIMUM-SESSION.md)
- [VOLUME-BUDGET.md](../../guides/VOLUME-BUDGET.md)
- [WORKOUT-GENERATION.md](WORKOUT-GENERATION.md)
- [LIMITATIONS-REGISTER.md](../reference/LIMITATIONS-REGISTER.md) (LIM-47)
- [DECISIONS.md](../decisions/DECISIONS.md) (DEC-TIME-01)

# Per-lift performance adjustment — evidence and implementation

**Status: implemented 2026-12-06 (`DEC-LIFT-READY-02`); advisory, downward-only, one step.**
This supersedes the 0–1 per-lift score of `DEC-LIFT-READY-01`. It is a transparent prior, not a
validated instrument.

---

## 1. Why a per-lift adjustment at all

The session is not uniform: the squat may be fine while the hinge is still fatigued. The app
already records what each lift did — e1RM, RIR and velocity — so the evidence exists without
asking the athlete anything before the session. This module turns that evidence into one signed
adjustment per lift.

It does **not** ask for a lift-specific readiness rating, and it makes no claim that the
adjustment is valid.

## 2. What the evidence supports

| input | evidence | what it can and cannot say |
|---|---|---|
| **RIR / RPE-based autoregulation** | A systematic review of 14 studies found RIR/RPE-based autoregulation increased 1RM, but the methods and comparisons were heterogeneous (Larsen 2021, ref 106) | Effort is a legitimate adjustment input; RIR is not a validated per-lift readiness measure |
| **Bar velocity** | Mean propulsive velocity in the squat is sensitive to acute fatigue, especially at 40% and 80% 1RM (Moura 2024, ref 107) | A performance/fatigue marker at a *standardised* load; the app's VBT data are sparse and not always at a fixed load |
| **e1RM trend** | The load itself is derived from e1RM; a falling e1RM at similar RIR indicates impaired performance | Noisy because e1RM is an Epley+RIR estimate |
| **Meta-session autoregulation** | A scoping review found subjective readiness measures often lacked validity evidence and fidelity was rarely reported (Ibrahim 2024, ref 108) | Strong caution: do not treat a per-lift adjustment as established |

**Conclusion:** there is no validated per-lift readiness questionnaire or composite. Combining
recent RIR, velocity and e1RM is a **transparent assumption**, not a finding. That is why the
adjustment can only lower a load.

## 3. The adjustment

```
adjustment = sum( w_i * (component_i - 0.5) ) / sum( w_i )
             over the components that are present
```

- Neutral components are **0.5** and contribute zero; a normal session leaves the adjustment
  at 0.
- **Renormalised by the weight present**, so the scale does not change with how many
  components happened to exist. A single bad component carries its own weight; neutral
  siblings dilute it.
- **Trigger:** `adjustment <= -0.15` **and** at least one performance component
  (`e1rm` or `vbt`) present. RIR alone never triggers: it is the noisiest input.
- No 0–1 score and no status bands.

| component | source | neutral | low / high |
|---|---|---|---|
| `e1rm` | latest session's best e1RM vs the median of the previous 28 days | ratio 1.0 | ±10% maps to 0 / 1 |
| `rir` | mean RIR of the last session's working sets | RIR 2 (target 2–3) | RIR 0 → 0.1; RIR 5 → 1.0 |
| `vbt` | mean actual velocity vs the VBT calibration median at the same rep count | ratio 1.0 | ±10% maps to 0 / 1 |

## 4. How the engine uses it

- The adjustment is computed for the exercises actually prescribed, from history **up to** the
  prescription date.
- If it triggers, the engine takes **one step** down the factor ladder for that lift:
  `1.00 → 0.95` (RIR +1), `0.95 → 0.90` (RIR +1), `0.90 → 0.85` (RIR +2). Never two steps,
  never up, and the injury ceiling still applies afterwards.
- The result is attached to `notes.per_lift_readiness` as
  `{adjustment, triggered, components, n_sets, last_date}` and cited on the affected items as
  `per_lift_adjustment:±x.xxx`; the warning says "per-lift adjustment applied". It is **not** a
  new rule and does not appear in the constitution.
- While the global readiness score still exists, the adjustment is only computed on scored
  days. The readiness removal makes it apply on every day; the injury ceiling is unchanged.

## 5. Limitations

- **It is retrospective.** Today's RIR/velocity do not exist before the session; the adjustment
  uses the last session. It is a prior, not a measurement.
- **RIR is imprecise.** Predictions can be off by ~2–5 reps depending on proximity to failure
  (Zourdos 2021, ref 101; Remmert 2023, ref 102), which feeds directly into the RIR component.
- **VBT is sparse and load-dependent.** A velocity target only exists for lifts with enough
  clean sets, and mixed loads make the comparison approximate.
- **No per-lift soreness/pain input.** The injury signal stands in for it.
- **Weights and the −0.15 trigger are arbitrary.** 0.20/0.15/0.15 and the threshold were chosen
  to let a corroborated performance drop dominate; they are `ASSUMPTION-25`, not fitted values.
- **Renormalisation fixes the scale, not the noise.** A single corroborated component can still
  trigger the step.
- **No prospective validation.** There is no trial showing that reducing a lift's load on this
  adjustment improves outcomes. Downward-only and one-step are the safety compromise.

## 6. What a future validation would need (not planned)

Recorded so the option is explicit; none of these is scheduled.

1. A lift-specific pre-session soreness rating (1–5), logged before the session.
2. A standardised velocity check at a fixed load, so VBT is comparable across sessions.
3. More measured e1RM tests, enabling an e1RM calibration report and a better trend baseline.
4. Prospective validation: does a triggered adjustment predict a missed rep or a worse session?

## References

Refs 47, 101–103, 106–108 in [`REFERENCES.md`](REFERENCES.md).

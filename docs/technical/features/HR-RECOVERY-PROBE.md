# Per-set heart-rate recovery: probe, display and decision

**Status:** released 2026-11-22 — display only. The number appears next to the set that produced it
in session detail (web and phone) with its caveat, and the session reports the final set's recovery
at one and two minutes. The probe was **retired from Today on 2026-12-18** (`DEC-HR-01`): the
`hr_recovery_probe` review card is gone and the corpus report lives under
**Legacy → Heart-rate recovery probe**. Nothing reads this value back. It shipped to production on
2026-11-22; no version tag was created, so the changelog entry remains under `[Unreleased]`.
`strength_coach.features.hr_recovery` is the single implementation;
[`tools/hr_recovery_probe.py`](../../../tools/hr_recovery_probe.py) is the CLI over it.

## Why this exists

Apple Watch sessions already carry what a per-set recovery number needs: `health_sample` stores
heart rate about every 5 s during a workout plus a ten-minute tail, `workout_link` binds the
workout to the session, and `workout_execution_event` records the `set_completed` taps. The
question was never whether it could be computed; it was whether it says anything.

## What the measurement showed

Four watch sessions, 71 set completions, 64 with both endpoints inside tolerance (coverage 0.901):

| Measure | Value |
|---|---|
| Delta 60 s after the set | median 12 bpm, SD 12.8, range roughly -18 to +43 |
| Within- vs between-session spread | 12.8 vs 7.1 bpm — the noise is the signal |
| Correlation with load | +0.283 |
| Correlation with set duration | about -0.5 in the first looser run (see note) |

Decisive failure: **within-session noise exceeds the between-session signal**. The load
correlation is below its 0.40 bar with the strict endpoint matcher this module uses; the earlier
ad-hoc run, which matched the end-of-set sample by nearest rather than last-preceding, measured
+0.51 and -0.57 for duration. Either way the conclusion is the same: the number tracks how hard
the set was, and it varies more inside one session than between sessions.

## How it is shown

- Session detail (web and phone) adds `hrr60_bpm` per set and a footnote stating the caveat:
  "tracks set duration and load; not a recovery measure". A set without both endpoints shows
  nothing — the derivation never interpolates.
- Session detail also reports recovery from the **final set** at one and two minutes, anchored to
  that set's completion rather than to the workout's `ended_at` tap — the tap can come minutes
  later, by which time the heart rate has already fallen, and the number would then measure how
  long the user took to stop the workout. The two horizons are reported independently and each may
  be absent. Heart rate often rises again after the session while the user moves around, so a
  two-minute value can be smaller than the one-minute value; that is the physiology, not a bug.
- Each exercise in the session outline shows the average and peak heart rate over its
  start-to-completion block when the linked workout has samples. The block includes the rest
  between that exercise's sets; it is descriptive, and a block with no sample shows nothing.
- The web History detail also draws the stored trace with those exercise blocks overlaid. It is
  zoomable (wheel/drag/reset), never interpolates gaps and is display-only.
- The **Legacy → Heart-rate recovery probe** panel shows the corpus figures and the verdict,
  read-only, from `GET /api/hr-recovery`. The retired Today review prompt and its 12-week
  cadence/snooze are gone; no active review reads this report.
- Nothing reads the value back: not adherence, not readiness, not the prescription, not the
  watch. It exists so the owner can see what was measured rather than take it on trust.

Values are only computed for sets whose clean rows still point at their workout set. A set created
or replaced by a session edit reports no value, which is why the per-set count (46 on the same
corpus at the time of writing) is lower than the corpus measurement's 64.

## When to re-run

Four sessions cannot prove absence of signal. Historically the probe was re-measured on a 12-week
cadence through the Today review prompt; that prompt was retired on 2026-12-18 (`DEC-HR-01`). The
report remains read-only under **Legacy → Heart-rate recovery probe**, and the CLI still runs on
the host that holds the database if the question is reopened under a new decision:

```
python tools/hr_recovery_probe.py --db data/coach.db
```

It applies the decision rule fixed in the module: coverage >= 0.70, within-session SD below
between-session SD, and |corr(delta, load)| <= 0.40. Do not move the bars after seeing a result,
and do not copy the database off the server to run it.

## Open question it exposed

**Closed as a design choice, 2026-12-18** (`LIM-72`; accepted 2026-11-22, closed with the probe's
move to Legacy under `DEC-HR-01`). `corr(hr_end, set_duration)` is negative, which is not
physiological. The watch's set boundaries are user taps, not sensor events, so "set duration"
measures tap-to-tap time and includes whatever the athlete did before tapping. The app will not
infer or synthesise set boundaries — the tap is the record of intent — so every timing-derived
quantity (tempo, time under tension, velocity, per-set recovery windows) is bounded by tap
precision and is therefore not computed. This is also the boundary that constrained the closed
watch motion metrics project
([`WATCH-MOTION-METRICS.md`](https://github.com/georgesdib/strength-app/blob/main/docs/history/WATCH-MOTION-METRICS.md)).
Revisit only if set boundaries can be observed without a tap, validated against labelled captures.

## Related

- **UI surface:** [UI-MAP.md](../reference/UI-MAP.md)
- **Evidence:** [REFERENCES.md](../reference/REFERENCES.md)
- **Decisions:** [DECISIONS.md](../decisions/DECISIONS.md)
- **Open questions:** [OPEN-QUESTIONS.md](../reference/OPEN-QUESTIONS.md)
- **Roadmap:** [ROADMAP.md](../../../ROADMAP.md)

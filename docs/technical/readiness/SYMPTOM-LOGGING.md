# SYMPTOM LOGGING — the 0–3 reading, and what to log when it settles

One number per region. Pre-session is the habit; when pain happens during a session, log it post-session. Every consumer now reads any timing: the regional signal, the local deload and the back rules all take the latest reading at or before the build date. Three consumers read the same rows, and
they read different things from them:

| consumer | reads | so it needs |
|---|---|---|
| `MOD-BACK-001` (back flare) | the **latest** `low_back` reading at or before the session date, any timing | a reading from today, not from three weeks ago |
| `PRG-EREC-001` (erector-ramp stability gate) | the same latest reading | the same |
| injury signal (`features/injury_signal.py`) | the **whole history** for a region: flares, last flare date, streak, prior flares, tolerated sessions | the flare to stay in history after it settles |

That split is why "it settled" is a **new reading**, not an edit of the old one:
`symptom_log` is append-only (migration 0003, tightened by 0005 with no-update and no-delete
triggers), and multiple rows per day are allowed with the latest winning.

## 1. The scale

`0`–`3` is the athlete's own agreed scale, with anchors in `private/docs/INFO-REQUESTS.md` §6.
The app does not reinterpret the anchors; it applies the flare definition to the number.

Display bands used by the UI are 0 none, 1 mild, 2 moderate, 3 severe. They are vocabulary
for the same scale, not a threshold: `flare_from` alone decides what a flare is.

## 2. What counts as a flare

Every positive reading is a flare, and a later level-0 reading is the only settlement
(`DEC-SYMPTOM-08`). Level 1 is **mild**: the back rule holds main lifts at RIR 2-4 and leaves
the erector dose alone. Level 2 or 3 keeps the full response — RIR 3-4 and the weeks 1-3
erector dose (`DEC-SYMPTOM-07`).

| reading | flare? |
|---|---|
| level `1` | **yes**, mild |
| level `2` or `3` | **yes**, full |
| level `0` | never |
| no reading at all | `unknown`, never "no flare" |

The retired **Settled within 48 hours** answer was removed on 2026-12-08: it could only be
answered retrospectively, so live logging always left it unknown, and the 0 row already ends
an episode. The definition lives in one place, `domain/symptoms.py::flare_from`.

On a back flare, `MOD-BACK-001` holds the session's essential items and any high-fatigue spinal
lift at a target of at RIR 2-4 (mild) or RIR 3-4 (full) and re-solves their load from their own
e1RM. On a full flare, direct-erector work also returns to **at most** the weeks 1–3 dose
(3 sets at bodyweight); a set already removed by another modifier stays removed. The
prescription records which items were held, reviewed unchanged or given the dose in
`notes["back_flare_review"]`.

## 3. Logging an episode

1. **Onset.** Log the level you have, before the session (for pain during a session, log it on that date with `--timing post_session`):

   ```bash
   strength-coach symptom --level 2 --note "sharp on flexion"
   ```

   - level **2 or 3** — a full flare.
   - level **1** — a mild flare. It stays one until a level-0 reading; there is no settlement
     answer to give.

2. **It settles.** Log a **new reading with level 0** on the day it is gone:

   ```bash
   strength-coach symptom --date 2026-10-28 --level 0 --note "settled after two days"
   ```

   This is the reading that ends the current flare. From that date the next prescription no
   longer applies `MOD-BACK-001`, and the injury signal's clean streak starts — dated from
   the **flare**, not from the clean reading.

3. **A niggle that is still there after 48 h.** Nothing needs doing: the level-1 row is still
   the latest reading and still a flare. Log level 1 again only if you want today's date on
   record; only the 0 ends it.

4. **Wrong value on today's row?** Append another row for the same date and region; the
   latest wins (`symptom_for_date`). Never edit or delete — the triggers refuse.

Worked example:

| date | level | why | effect from that date |
|---|---|---|---|
| 2026-10-26 | 2 | onset, sharp | full flare: `MOD-BACK-001` at RIR 3-4, erector dose ceiling, ramp holds |
| 2026-10-28 | 0 | gone after two days | back rules clean; streak starts at the 26th |
| 2026-11-03 | 1 | mild tightness | mild flare: RIR 2-4, no dose cut, ramp holds |
| 2026-11-05 | 0 | gone | back rules clean; streak starts at the 3rd |

## 4. How often to log

- Pre-session on training days is the intended habit. The back rules use the latest reading,
  so silence is not "no flare" — it is `unknown`.
- A reading older than `max_entry_age_days` (14, `config/injuries.v1.yaml`) makes the injury
  signal `insufficient` rather than healthy.
- A loaded date counts as **no flare recorded** only when a qualifying reading exists
  within the next `verify_within_days` (7), or a same-day `post_session` reading exists, and
  none is a flare. Unlogged stays `unverified`.
- A same-day `pre_session` reading is not follow-up; if it is a flare, the load is
  `symptomatic_load`. A follow-up flare is `flared`. The four states partition loaded dates.
- For each `(region, date, timing)`, only the latest row participates in the signal. An
  append-only correction therefore supersedes an earlier row for the signal, while the raw
  history keeps both.
- Rest alone earns no credit: the streak only counts once loaded sessions have a qualifying
  no-flare follow-up (`DEC-BACKSIGNAL-01`).

## 5. What not to do

- **Do not log 0 to "clear" a flare you still have.** It makes the safety gate pass by
  assertion, which is the failure mode the flare definition exists to prevent.
- **A post-session row does reach the back rules** (`DEC-SYMPTOM-07`): the latest reading at or
  before the build date wins whatever its timing. Log the 0 when the pain is gone; don't expect
  an old morning zero to keep clearing a newer flare.
- **Do not back-date a clean reading to before a session you already trained.** The row is
  dated, and the date is the evidence.
- **Do not treat a character as a diagnosis.** "Clicking" or "tingling" is a description you
  chose. Nothing reads it, and it cannot trigger anything on its own (`DEC-SYMPTOM-05`).

## 6. Why a level 1 is always a flare

There is no self-dismissal: a safety gate must not pass by silence, and the only observation
that a flare ended is a later level-0 reading. A transient niggle is handled by the mild tier
(effort-only, no erector dose cut) rather than by asking the athlete to predict the future at
onset. If the pain is gone, log the 0 and the prescription is clean from that date.

## 7. Optional session and lift attribution

A reading may optionally name one completed session, at most one lift actually performed in
that session, a required onset date and a required confidence label
(`possible`/`likely`/`strong`). It is display and review only, with one exception: the local
reactive deload's scope may narrow to the attributed lift (`DEC-PROGRAMME-15`, below). It has no
effect on the flare rule, the injury signal, suitability, selection or load, and is not a
predictor input.

How to record it:

1. set the reading date and timing;
2. set **onset** first; the session picker then offers completed sessions within the
   configured lookback (7 days) — strictly before onset for `pre_session`, on or before onset
   for `post_session`/`next_morning`;
3. choose a session, then optionally one lift performed in it;
4. choose confidence. A session requires onset and confidence; a lift is optional, so
   “session only” is valid.

A correction appends a new symptom row with the same region, date and timing; the latest row
wins for display. Historical rows without attribution stay `NULL`, which means **not
recorded**, never “no trigger”. If no session fits, leave attribution empty and put the
context in the note. The session picker does not infer causation; the label is
**athlete-attributed / suspected**.

See [`INJURY-ATTRIBUTION-PLAN.md`](../../plans/INJURY-ATTRIBUTION-PLAN.md) and `DEC-INJURY-06`.

## 8. Regions, characters and sides

The reading is still **one number per region**. What expanded is where it can be recorded and
what else can be attached to it.

**Regions.** Eleven training-relevant groupings are configured in
`config/injuries.v1.yaml`: shoulder, biceps (shown as *Elbow / upper arm*), forearm, upper
back, low back, core, hip / groin, quadriceps, knee, hamstring and lower leg. They are training
groupings, not clinical diagnoses. The three original ids — `low_back`, `biceps`, `knee` — are
unchanged; `biceps` keeps its id and widens only its label, because history, the CLI and the
API already use the id (`DEC-SYMPTOM-03`).

**Per-region policy.** Every region is in the injury signal and in the local deload. A region
can be taken out of either consumer with `policy: {signal: false, deload: false}` in the
config — a config change, never a code change (`DEC-SYMPTOM-06`). `signal: false` keeps the
logs and the deload but removes the load ceiling; `deload: false` keeps the signal but never
eases a prescription. Nothing else about the region changes.

The signal caps load **only while a flare is being reported**. `monitoring` is advisory: a
clean reading raises no ceiling, because a rule that lowers training whenever you log honestly
is a rule that teaches you not to log (amendment to `DEC-INJURY-04`).

**Characters.** Any number of descriptors can attach to one reading: `pain`, `sharp_pain`,
`stiffness`, `tenderness`, `muscle_soreness`, `weakness`, `reduced_rom`, `swelling`,
`instability`, `numbness`, `tingling`, `cramping`, `mechanical` (clicking / catching / locking).
They live in `config/symptoms.v1.yaml` and are stored in `symptom_character` (migration `0086`).
Nothing reads them: no rule, no signal, no deload trigger. Muscle soreness stays separate from
pain, weakness stays separate from pain, and a "mechanical" label cannot change a prescription
on its own (`DEC-SYMPTOM-05`).

**Side** is one optional value: `left`, `right`, `bilateral`, or `central` (central / not
applicable, so a midline symptom is not forced into left or right). It is description too.

**Where regions are still collapsed on purpose.** Two reporting summaries aggregate across
regions: attendance's "injury-free weeks" keeps the latest reading per region (in log order), treats
a day as flared when *any* region's latest level is 2 or more, and counts only complete
Monday-Sunday weeks inside the requested range; the readiness feedback's flare flag is true when
*any* region flared in its window. Both are descriptive reporting, labelled as such, and neither
feeds a rule. The velocity report reads `low_back` pre-session explicitly and now says so in its
correlation label.

**The local reactive deload.** Two consecutive *relevant* flaring exposures of a region
(weighted working sets reaching its `min_session_load`) can reduce one set, 10% load and +1
RIR on just the exercises that region loads. It runs for every region with `policy.deload:
true`, which is every region in the shipped config. The full-session consecutive-flare trigger
was retired on 2026-12-08 (`DEC-PROGRAMME-16`): a back flare runs through this regional path with
the low-back map. The spinal-overload trigger can pre-empt it, but it is scoped to the
high-fatigue spinal lifts that compose the weekly cost, and the reducer compares against the
factor already applied, so the ceiling and the deload cannot multiply into a double load cut. An exposure with no reading is skipped, a
clear reading resets the sequence, and the deload ends when a later non-flare reading arrives —
never because time passed. With `reactive.local.scope: attributed` (the default) the scope
narrows to the lift(s) recorded on the qualifying readings when the attribution
confidence is in `reactive.local.scope_confidences` (`likely`/`strong` as shipped),
the lift is in the region map, the evidence is fresh and the region's
`policy.attribution_scope` allows narrowing; otherwise the mapped scope applies.
The low back ships with attribution-scope narrowing disabled, so it keeps the map
unless that per-region switch is changed (`DEC-PROGRAMME-15`, INJURY-SIGNAL §4.7).

**What is deliberately absent.** No 0–10 scale in this release, no trend field, no
character-to-diagnosis mapping and no character-driven rule. A finer scale needs a table
rebuild and a re-derived flare threshold, and nothing yet justifies either; the bands above
give the vocabulary without changing what the number means.

```bash
strength-coach symptom --region shoulder --level 2 \
  --char pain --char stiffness --side left --note "overhead press"
```

## Related

- **Decisions:** [DECISIONS.md](../decisions/DECISIONS.md) — `DEC-SYMPTOM-01` (one number, now per region),
  `DEC-SYMPTOM-02` (the flare definition), `DEC-SYMPTOM-03` (regions stay separate),
  `DEC-SYMPTOM-04` (an unrecorded settlement is not a settlement), `DEC-SYMPTOM-05`
  (characters are description), `DEC-SYMPTOM-06` (per-region policy), `DEC-INJURY-05`
  (verification correction), `DEC-INJURY-06` (optional attribution).
- **Open questions:** [OPEN-QUESTIONS.md](../reference/OPEN-QUESTIONS.md) — Q25, closed by `DEC-SYMPTOM-04`.
- **Roadmap:** [ROADMAP.md](../../../ROADMAP.md) §3.3 (symptom input) and §4.7 (injury signal).
- Schema and consumers: [DATA-MODEL.md](../architecture/DATA-MODEL.md) §11.5, [INJURY-SIGNAL.md](INJURY-SIGNAL.md).

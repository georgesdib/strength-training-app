# SYMPTOM LOGGING — the 0–3 reading, and what to log when it settles

One number per region. Pre-session is the habit; when pain happens during a session, log it post-session — the regional signal and the local deload read every timing, while the back rules read pre-session only. Three consumers read the same rows, and
they read different things from them:

| consumer | reads | so it needs |
|---|---|---|
| `MOD-BACK-001` (back flare) | the **latest** `low_back` pre-session reading at or before the session date | a reading from today, not from three weeks ago |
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

| reading | flare? |
|---|---|
| level `2` or `3` | **yes**, whatever `settled` says |
| level `1` with `settled_within_48h = no` | **yes** |
| level `1` with `settled_within_48h = yes` | no |
| level `1` with `settled_within_48h = unknown` (the default) | **yes** — no settlement is recorded, so it is not settled (`DEC-SYMPTOM-04`) |
| level `0` | never |
| no reading at all | `unknown`, never "no flare" |

The Athlete page labels this field **Settled within 48 hours**; leaving it on `unknown` is the
same as answering `no`.

So `settled_within_48h` answers exactly one question, and only for a level-1 reading: *is it
confirmed to have settled over the last two days?* Only a recorded `yes` clears it. An
unrecorded answer counts as **not** settled, because a missing observation is not evidence that
it settled (`DEC-SYMPTOM-04`). For level 2–3 the field is recorded but ignored, because
severity already decides. The definition lives in one place, `domain/symptoms.py::flare_from`.

On a flare, `MOD-BACK-001` holds the session's essential items and any high-fatigue spinal
lift at a target of at least RIR 3 and re-solves their load from their own e1RM. Direct-erector
work returns to **at most** the weeks 1–3 dose (3 sets at bodyweight); a set already removed by
readiness stays removed. The prescription records which items were held, reviewed unchanged or
given the dose in `notes["back_flare_review"]`.

## 3. Logging an episode

1. **Onset.** Log the level you have, before the session (for pain during a session, log it on that date with `--timing post_session`):

   ```bash
   strength-coach symptom --level 2 --note "sharp on flexion"
   ```

   - level **≥ 2** — it is a flare now. `--settled no` is the honest value (it has not
     settled), but it changes nothing; the flare comes from severity.
   - level **1** — it is a flare until a settlement is recorded, so say which:
     `--settled yes` if it has settled within 48 h (a niggle already on its way out),
     `--settled no` if it has not. Omitting the flag (`unknown`) behaves like `no` and fails
     safe.

2. **It settles.** Log a **new reading with level 0** on the day it is gone:

   ```bash
   strength-coach symptom --date 2026-10-28 --level 0 --note "settled after two days"
   ```

   This is the reading that ends the current flare. From that date the next prescription no
   longer applies `MOD-BACK-001`, and the injury signal's clean streak starts — dated from
   the **flare**, not from the clean reading. Leave `settled` alone on a 0 row: the question
   belongs to the episode, not to the clean reading.

3. **A level-1 niggle that is still there at 48 h.** Log level 1 again with `--settled no`.
   That reading is the flare; the erector ramp holds and the back modifier applies from that
   date. This is the only case where you *must* set the field deliberately.

4. **Wrong value on today's row?** Append another row for the same date and region; the
   latest wins (`symptom_for_date`). Never edit or delete — the triggers refuse.

Worked example:

| date | level | settled | why | effect from that date |
|---|---|---|---|---|
| 2026-10-26 | 2 | no | onset, sharp | flare: `MOD-BACK-001`, ramp holds |
| 2026-10-28 | 0 | — | gone after two days | back rules clean; streak starts at the 26th |
| 2026-11-03 | 1 | unknown | mild tightness, no settlement recorded | flare (fails safe) until a settled or clean reading |
| 2026-11-05 | 1 | no | still present at 48 h | flare: ramp holds |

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
- **Do not expect `--settled yes` to excuse a level 2.** Severity decides.
- **Do not log post-session and expect the low-back rules to see it.** Only `pre_session` rows
  drive `latest_symptom`. The regional injury signal and the local deload read every timing, so
  post-session is the correct row for pain that happened during a session.
- **Do not back-date a clean reading to before a session you already trained.** The row is
  dated, and the date is the evidence.
- **Do not treat a character as a diagnosis.** "Clicking" or "tingling" is a description you
  chose. Nothing reads it, and it cannot trigger anything on its own (`DEC-SYMPTOM-05`).

## 6. Why an unanswered settle question is a flare

A level-1 reading with `settled` left at `unknown` counts as **not settled**, so it is a flare
(`DEC-SYMPTOM-04`, closing Q25). The reason is the same one that makes a missing reading
`unknown` rather than "no flare": a safety gate must not pass by silence. One conservative
session is the cost, and the remedy is one word — record `--settled yes` when it has settled.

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
true`, which is every region in the shipped config. Full-session triggers run first and win,
and the reducer compares against the factor already applied, so a flaring region's ceiling and
the deload cannot multiply into a double load cut. An exposure with no reading is skipped, a
clear reading resets the sequence, and the deload ends when a later non-flare reading arrives —
never because time passed. With `reactive.local.scope: attributed` (the default) the scope
narrows to the lift(s) recorded on the qualifying readings when the attribution is
`likely`/`strong`, the lift is in the region map and the evidence is fresh; otherwise the
mapped scope applies, and the low back always keeps the map (`DEC-PROGRAMME-15`,
INJURY-SIGNAL §4.7).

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

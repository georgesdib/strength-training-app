# INJURY SIGNAL — from a symptom number to a decision the athlete can inspect

The app records a 0-3 symptom level per region. That number alone is not a recovery status:
it says how today feels, not whether a tissue has tolerated training. This document explains
what the injury signal does with the number, what evidence stands behind each choice, and
where the model is coarse on purpose.

It replaces the single back-progression summary described in the earlier version of
[CONTINUITY.md](CONTINUITY.md) §2. Decisions: `DEC-INJURY-01`, `DEC-INJURY-02`,
`DEC-INJURY-03`, `DEC-INJURY-05`, `DEC-INJURY-06`, `DEC-SYMPTOM-03`. Config: [`config/injuries.v1.yaml`](../../../config/injuries.v1.yaml).
Code: [`strength_coach/features/injury_signal.py`](../../../strength_coach/features/injury_signal.py).

> **This is not medical clearance.** A symptom-free streak is weak positive evidence. The
> signal may suggest reviewing a suitability rating; it never sets one, never clears a
> constraint, and never substitutes a lift.

---

## 1. One general signal, one per region

The athlete asked for a general signal plus a per-injury signal, starting with **low back**,
**biceps** and **knee**, with more injuries addable later. The shape is therefore:

- a **general** status, the worst of the regions (a live flare outranks a review suggestion,
  which outranks monitoring, which outranks "no data");
- one **region signal** each, with its own streak, its own window and its own tolerance count.

Regions are configuration, not code. Adding an injury means appending a block to
`config/injuries.v1.yaml` and logging against it with `strength-coach symptom --region`.
The region name is the same string written to `symptom_log.region`.

The per-region summary is what the athlete reads. It deliberately carries the numbers it used
(window, required sessions, tolerated vs loaded) so it can be argued with.

The signal is **history**, not permission. The veto mechanism is still `athlete_constraint`
(`severity = hard_exclude`) plus `exercise_suitability`; a `review` here never edits either.
An injury can therefore exist in three places without contradiction: a constraint (what is
forbidden), a suitability rating (what the athlete will do), and a signal (what the loading
history shows).

---

## 2. What "tolerated loading" means

This was the open question. There are three candidate definitions, and only the third is
honest.

**(a) Any loading counts.** This is the weakest option. It credits a month of training at any
intensity and cannot distinguish a hard hinge session from a warm-up. It also rewards the
behaviour the signal is meant to check, not the response to it.

**(b) Loading above a minimum dose counts.** Necessary but not sufficient. A region is
"loaded" when the session's work sets on linked exercises reach a threshold: direct loading
weighs 2, indirect 1, and the default threshold is 2. An enabled region validates with at least
one direct **or indirect** link; a region with neither is rejected because no exercise can load
it. So one direct set, or two indirect sets, makes a session count. This stops a single unloaded set from being evidence, but it
still says nothing about whether the loading was *tolerated*.

**(c) Loading followed by evidence of no flare counts.** This is the definition used. A
loaded date is classified as **no flare recorded** only when:

1. the session loaded the region at or above the minimum dose, and
2. at least one qualifying symptom reading for that region exists in the **7 days after**
   the session, or a same-day `post_session` reading exists, and
3. **no reading in that follow-up set is a flare**.

A loaded date with no qualifying follow-up is **unverified**. It is counted and displayed,
but it never satisfies the review requirement. Missing input is `unknown`, not `pass`
(AGENTS.md invariant 12) — the same rule that makes an empty symptom log `unknown` rather
than "no flare".

A loaded date is classified in this order:

| state | meaning |
|---|---|
| `flared` | a same-day `post_session` follow-up is a flare; tolerance is denied |
| `symptomatic_load` | no follow-up flare, but a same-day `pre_session` reading is a flare: the region was loaded while already symptomatic |
| `tolerated` | at least one qualifying follow-up and none is a flare; display it as **no flare recorded in the follow-up window** |
| `unverified` | no qualifying follow-up |

`loaded = tolerated + flared + symptomatic_load + unverified`. The display wording no longer
claims that a session was "verified tolerated"; the stored API keys keep their historical
names for compatibility.

A **level-0 reading** ends an episode; a flare logged on a later day while the region is still
flaring is a continuation of the same episode. The loaded window starts at the episode's first
reading, so a continuation does not push the earlier loaded date out of the window
(`DEC-SYMPTOM-09`). A new episode after a 0 starts a new streak, and a load that followed the
first flare of an old episode is then outside the current recovery window. That is a
consequence of counting only the current episode, not a claim that the earlier load was
harmless.

Four rules are deliberate:

- **Latest row wins inside the signal.** For each `(region, logged_on, timing)`, only the
  greatest `log_id` participates. A correction therefore replaces a superseded flare or clean
  row for the signal; the raw history still shows every row.
- **A pre-session log on the next training day is enough.** It is the natural logging cadence,
  and it reflects the state after the previous session. The window is 7 days so a normal week
  of training self-verifies.
- **A same-day `post_session` reading counts; a same-day `pre_session` reading does not.** The
  former follows the load; the latter precedes it. A same-day `pre_session` flare marks the
  load `symptomatic_load` instead of silently passing.
- **A flare in the follow-up set disqualifies the date even if a later reading is clean.** A
  flare that appears the next day is evidence the load was too much; waiting it out does not
  make the date tolerated.

### What this definition cannot tell you

- **It is not adaptation.** Symptoms can stay quiet while tissue adapts, and can flare while
  tissue is adapting normally. The signal measures *symptom response to load*, not healing.
- **The readings are self-reported and unblinded.** There is no sham control and no clinician
  in the loop.
- **A late flare is invisible.** A reaction that appears after the 7-day window is attributed
  to something else.
- **It inherits the scale's coarseness.** A 0-3 scale cannot reproduce the pain-monitoring
  rules used in tendinopathy rehabilitation (which work on a 0-10 scale and a 24-hour
  response). The app therefore uses the direction of the response, not a pain ceiling.

The evidence for pain-guided rather than rest-based progression comes from tendinopathy, not
from the low back: in a randomised trial of 38 patients with Achilles tendinopathy, continuing
tendon-loading activity under a pain-monitoring model produced no worse outcomes than six
weeks of active rest ([Silbernagel 2007](https://doi.org/10.1177/0363546506298279)). For
patellofemoral pain, a 12-week programme built on activity modification, load management and
pain monitoring produced 86% treatment success at 12 weeks and 81% at 12 months in 151
adolescents ([Rathleff 2019](https://doi.org/10.1177/0363546519843915)). Neither trial is
about back pain, and neither validates a 7-day verification window; the window is a
design choice (`ASSUMPTION-09`).

---

## 3. Why the window scales with prior flare episodes

Four weeks was never a finding. It is now the **base**, and it grows with the number of
previous flares for that region:

```
window_days      = min(28 + 14 × prior_flares, 84)
tolerated_needed = min( 4 +  2 × prior_flares, 12)
```

`prior_flares` counts **completed episodes** before the current one. A continuation reading on
a later day is the same episode, so it neither resets the loaded evidence nor adds a prior
flare; only a level-0 reading closes an episode (`DEC-SYMPTOM-09`). The episode being recovered
from is not evidence of a recurring problem.

The evidence for scaling is reasonably direct. In a prospective inception cohort of 250 people
who had recovered from an episode of low back pain, 69% (95% CI 62-74) had a recurrence within
12 months, median time to recurrence 139 days, and **more than two previous episodes predicted
recurrence** (p < 0.01), along with awkward postures and more than five hours of daily sitting
([da Silva 2019](https://doi.org/10.1016/j.jphys.2019.04.010)). A 2025 cohort found 38%
recurrence ([Huang 2025](https://doi.org/10.1002/ejp.4793)).

So a prior-episode count is a real risk marker, and a fixed certificate for everyone
over-states recovery for the person who flares repeatedly. The **size** of the step (14 days,
2 sessions) is not measured (`ASSUMPTION-08`): the literature gives a direction and a
predictor, not a dose-response curve for required symptom-free time.

There is also no evidence that *any* fixed symptom-free period means tissue clearance. The
window is a prompt to look, not a threshold of healing.

---

## 4. Linking an injury to the lifts that load it

The athlete asked to cross-check the injury against exercise selection: link the injury to the
lift. Every region therefore declares which exercises load it, by canonical taxonomy property
rather than by log name:

```yaml
low_back:
  links:
    direct:   {patterns: [erector_extension, hinge, hinge_unilateral], flags: [direct_erector]}
    indirect: {patterns: [squat, ...], muscles: [erectors], flags: [high_fatigue_spinal]}
```

Direct loading weighs 2, indirect 1. The mapping is **exposure, not causation**
(`ASSUMPTION-10`): "this lift loads that region" is a mechanical statement, and it does not
claim the lift caused the injury or that avoiding it prevents recurrence.

### 4.1 Low back

Linked: erector work, all hinges (trap bar, sumo, conventional, RDL, good morning, rack pull),
squats and carries as indirect. This reuses the existing taxonomy properties, so the
`SPINAL-COST` work and this signal cannot drift apart.

The evidence does not support banning loading. Exercise treatment is probably effective for
chronic low back pain compared with no treatment (moderate certainty, mean difference −15.2 on
a 0-100 pain scale) ([Hayden 2021](https://doi.org/10.1002/14651858.CD009790.pub2)). What
matters for this signal is the *response* to loading, which is exactly what the tolerated
count measures. The one caveat is that the cohort evidence is about episodes of pain, not
about heavily loaded barbell work; the app cannot say a heavy hinge is safe, only that it was
loaded and followed by a quiet reading.

### 4.2 Biceps / elbow flexors

Linked directly: elbow flexion, vertical pulls (pull-ups, chin-ups) and horizontal pulls
(rows). Pressing (bench, overhead, triceps extension) is linked *indirectly*: it loads the
elbow as an extensor demand, which makes it a real elbow exposure and a poor direct biceps
claim (`DEC-INJURY-08`). Because indirect links still count toward the deload scope, a
biceps/elbow reading can ease pressing days.

This is the weakest evidence of the three. A scoping review of physical-therapy interventions
for long-head biceps tendinopathy found 14 eligible articles, mostly of modalities, and
concluded there is "a dearth of evidence detailing the conservative management"
([McDevitt 2024](https://doi.org/10.1016/j.bjpt.2023.100586)). Exercise and eccentric training
appear among the interventions used, but no loading protocol is established.

The model also cannot see grip: a supinated curl and a neutral-grip row are not distinguished,
and grip and shoulder position change biceps demand. That makes the linkage coarse rather than
precise, which is stated rather than hidden.

Distal biceps **repair** is a different case and is not modelled: return to sport after repair
averages 6.3 months in a review of 42 studies and 1093 patients
([Boufadel 2025](https://doi.org/10.1177/03635465241295618)). A repaired tendon is a surgical
timeline, not a load-tolerance signal, and the app should not pretend otherwise.

### 4.3 Knee

Linked directly: squats, split squats, knee extension, knee flexion, Nordic hamstring work and
jump/landing. Indirectly: hinges and carries.

Exercise is the standard treatment for patellar tendinopathy, but the evidence is weak: a
Cochrane review of seven trials and 211 athletes found very-low-certainty evidence for pain
versus no treatment, and **no trial measured adverse events**
([Lopes 2025](https://doi.org/10.1002/14651858.CD013078.pub2)). That absence is a reason to
keep the signal advisory and to keep recording symptoms, not a reason to assume exercise is
risk-free.

For patellofemoral pain the load-management approach has better support
([Rathleff 2019](https://doi.org/10.1177/0363546519843915)), and it is the model this signal
follows: reduce or modify loading when symptoms rise, progress when they settle.

Knee loading is the least specific of the three: patellofemoral pain, patellar tendinopathy
and meniscal symptoms are different tissues with different aggravating movements, and the app
records one "knee" region. The signal is therefore a general knee-load history, not a
diagnosis-specific one.

### 4.4 Athlete-attributed symptoms are separate

A symptom may optionally carry an athlete-attributed session and lift (`DEC-INJURY-06`). The
region panel shows these in a separate **athlete-attributed symptoms** block. They are not
merged into `linked_exercises`, and the signal's status, counts and recommendation never read
them. The one exception is the local reactive deload's scope (§4.7, `DEC-PROGRAMME-15`); the
signal itself still never reads attribution. The label is a suspicion, not a cause.

### 4.5 One staleness bound, two consequences

`max_entry_age_days` (default 14) is a single key, and two consumers read it differently on
purpose:

- **The signal** treats a reading older than the bound as *insufficient*. It cannot support a
  claim about today, so the region reports unknown rather than recovered.
- **The local deload** keeps the deload and marks the evidence stale. Missing is not recovery,
  so an unread region is not a cleared region.

They are not two thresholds and there is no second setting: the same day count answers "can
this support a claim?" and "should the easing still apply?". `lookback_days` in
`config/deload.v1.yaml` is a different bound — how far back a flaring exposure still counts in
the sequence — and does not touch staleness.

### 4.5a Which reading belongs to which session

The regional sequence is built from *loaded exposures*, and each one has its own reading: a
symptom logged on the session day (any timing) or the next morning as `next_morning`. A loaded
session with neither is unknown and is skipped, so the walk continues to the older exposures.

The reading is never taken as "the latest reading at or before that date". Doing that made one
old flare describe two different sessions, and let a clear reading from weeks earlier end a
sequence it never observed (`DEC-PROGRAMME-21`). The distinction matters because the two
mistakes push in opposite directions: one manufactures a deload, the other hides a real
sequence.

### 4.6 What clears a local deload

A local reactive deload clears with a level 0 reading. The wording is identical in the CLI, the
dashboard card and the prescription warning, so it is one rule read in three places rather than
three paraphrases of it. The rule is `flare_from(level)`: any positive level is a flare and the
deload stands (`DEC-SYMPTOM-08`).

### 4.7 Attribution-scoped local deload

The regional deload's scope can use the athlete's own attribution (`DEC-PROGRAMME-15`). With
`reactive.local.scope: attributed` (the default), the scope is the lift(s) named on the
qualifying flare readings when all of these hold:

- the reading names a lift, not only a session;
- its confidence is in `reactive.local.scope_confidences` (`[likely, strong]` as shipped;
  `possible` stays display-only unless configured in);
- the lift is in the region's linked set (the exposure map);
- the region's evidence is fresh (a stale reading keeps the map, as it keeps the deload);
- the region's `policy.attribution_scope` is true (`low_back` ships false, because the
  whole-session back response owns that flare and the low back has no injury ceiling;
  the per-region switch is editable in Settings and read by both prescription paths,
  and it controls only this narrowing — never whether the deload fires).

The union across the qualifying run is the scope. If no attribution is usable, or the setting is
`mapped`, the region map applies. An unusable attribution is listed in `attribution_notes` under
the region and in the evaluation diagnostics, so the fallback is visible, never silent. Provenance
is exposed as `scope_source` (`mapped`, `attributed`, or `mixed` across regions) and
`attribution` (lift, label, confidence, exposure date); the prescription warning and the Today
banner name the attributed lift instead of claiming a whole-region cut. The trigger, clear rule,
ceiling and reducer are unchanged; a spinal-overload decision can still pre-empt the regional
one, but it is scoped to the spinal lifts. This decides which items a regional deload touches,
never whether it fires.

### 4.8 How selection and availability use the map

The exposure map is not a blanket contraindication list. A **full flare** (level 2-3) excludes
every linked lift, direct and indirect. A **mild flare** (level 1) excludes only the direct
links; its indirect links stay eligible and the regional deload eases them
(`DEC-INJURY-09`). A mild shoulder reading therefore removes pressing without deleting every
pull, and a mild low-back reading removes hinges while leaving squats, which are indirect, to
the back tier at RIR 2-4. Non-active regions contribute nothing, and an active region with no
recorded level is treated as a full flare, so a missing field fails safe rather than opening.

When a region is `active`, the resolver also applies a **soft** preference among the lifts that
remain eligible. It scores the prescription's load on each active region from the demand
catalogue, using the reviewed region-to-demand weights in
`config/injury-preference.v1.yaml`, and adds a small penalty to the beam score; the highest
active-region load is the one reported. It cannot exclude a lift, boost one, or change
feasibility, and it does nothing for `monitoring` or `review` statuses. Unknown demand is neutral.
If the lower-load primary lift is not top-set eligible, a requested top set becomes `fallback`
with reason `safety_override` (`DEC-RESOLVER-40`,
[plan](../../plans/INJURY-AWARE-SELECTION.md)).

### 4.9 Provocation: a lift that irritates without loading it

Not every aggravating lift is a load link. The low-bar competition squat does not train the
shoulder, but the bar sits on the posterior shoulder in a position that demands shoulder
extension and external rotation, so the **position** provokes the region while the region is
never the loaded tissue. The exposure map cannot express that: calling it a `direct` link would
make every squat session count as shoulder load and earn shoulder recovery evidence it did not
earn.

So a region may declare a third relationship:

```yaml
shoulder:
  links:
    direct:    {patterns: [horizontal_push, vertical_push, ...]}
    indirect:  {patterns: [horizontal_pull, vertical_pull, ...]}
    irritants: {exercises: [competition_squat]}
```

The clause takes the same four selectors and the same load-time vocabulary checks as `direct`
and `indirect`, including pattern slugs, so `patterns: [squat]` would exclude the whole family.
Three rules differ from a load link, and each is the point:

- **Ungraded.** A provoked lift is excluded at any `active` reading, level 1 included. A mild
  flare spares an indirect *load* because that work can be eased; a provocation cannot, because
  the position does not become safer at a lighter weight (`DEC-INJURY-10`).
- **Never exposure.** It is absent from `linked_exercises`, `weight()` returns 0 for it, and it
  never enters the deload scope. It adds no loaded session, no tolerated-session evidence and no
  effect on the review certificate. An irritant can never make a region look trained.
- **Visible.** The region payload carries `irritant_exercises`, the Athlete → Injury table
  renders it as `provoked by`, and the CLI prints the same line, so the athlete can see why a
  lift disappeared from a session.

The claim is mechanical in the same sense as the load map, and equally not a causal claim
(`ASSUMPTION-10`): "this position provokes that region" is not "this lift caused the injury".
Classifying a lift as provoking is the athlete's or coach's judgement rather than a measured
property (`ASSUMPTION-61`).

There is no UI editor: the Athlete → Injury table displays the link, and adding or removing one
is a config change — the step-by-step is [INJURY-CONFIG.md](../../guides/INJURY-CONFIG.md) §3.8.

An **irritants-only** region is legal: a region whose only job is excluding a provoking lift is
coherent, and demanding a loading link would force an exposure claim the athlete does not have.
It can only ever report a flare or plain `monitoring`, because it has no exposure to build the
review certificate from. It still needs a row in `config/injury-preference.v1.yaml`, because
that loader requires every region; the row is inert for a region with no load links.

### 4.10 No added volume on a pattern an active injury loads directly

The load ceiling (§5) shortens a lift's load and raises its RIR; `MOD-BACK-001` owns the
back's effort and erector dose. Neither limits how much **volume** a session adds, so the weekly
budget and under-MEV could stack a large accessory dose on a pattern that was flaring — the
motivating case was seven seated-cable-row sets on a mild shoulder flare. `MOD-INJURY-001`
closes that gap (`DEC-INJURY-12`).

While a region is `active`, a movement pattern whose **direct** links load it receives no
*added* volume: `MOD-VOL-003` will not top it up, `MOD-VOL-002` will not add its accessory set,
and `MOD-VOL-004` will not select it as a compensation receiver. The rule removes nothing by
itself. The template's sets stand, and the budget, MRV cap or spinal cap may still trim the
pattern — the gate blocks additions, not training.

Compensation is the third additive step, so a blocked pattern is skipped as a receiver and the
next eligible one may take the slot; when no receiver is eligible the slot is not applied. The
skip is recorded in the compensation note's `injury_blocked` list rather than repeated as a
warning, because the budget or under-MEV already names the pattern when either tries to add to
it (`DEC-INJURY-13`).

Only direct links are blocked. An indirect link is braced/stabilising work that the injury
ceiling already eases, so it stays eligible for added volume; a mild shoulder reading therefore
freezes the presses without freezing every pull. The low back is included, unlike the load
ceiling, because this lever adds volume and `MOD-BACK-001` never limits the set dose.
Monitoring contributes nothing, matching the rest of the signal.

The gate is reported by the budget and by under-MEV as
`MOD-INJURY-001: no added volume on <pattern> (<region>)`, so a short week on a flaring
pattern is explainable from the session's warnings. The compensation skip is visible in the
prescription's compensation note instead (see above).

---

## 5. Statuses

| status | meaning |
|---|---|
| `unknown` | no reading for the region; nothing can be said |
| `insufficient` | the last reading is older than 14 days; a stale reading cannot speak for today |
| `active` | the latest reading is a flare (level ≥ 2, or level 1 that did not settle in 48 h — an unrecorded settlement counts as not settled) |
| `monitoring` | readings exist, no active flare, and the review bar is not met. **Advisory: it does not cap load** |
| `review` | streak ≥ window **and** loaded dates with no flare recorded ≥ requirement, with no active flare |

`review` produces a recommendation to consider re-rating the lifts that load the region. It
does not change any rating. The 2026-11-01 verification correction can move a historical
status in either direction: removing a superseded flare can add credit, while a same-day
pre-session flare removes it. That is a correction to how the agreed rule is evaluated, not a
new threshold. A flaring region adds an advisory warning to a prescription that loads it; the
low back is excluded from that warning because `MOD-BACK-001` already reports it and a
duplicate would bury the modifier. A monitored region gets a parallel advisory that says the
load is unchanged, so visibility is not lost when the ceiling is: monitoring used to cap load
at 80/85%, which punished honest logging and treated a region with no flare history as though
it were recovering from one (amendment to `DEC-INJURY-04`). Only `active` caps.

---

## 6. Adding an injury

1. Append a region to `config/injuries.v1.yaml` with its `links` and, if it needs different
   numbers, any of the window keys. A region that is only being *recorded* needs no links at
   all and can start `policy: {signal: false, deload: false}`. Use `links.irritants` when a lift
   provokes the region by position without loading it (§4.9); it counts as a link for
   validation but never as exposure.
2. Add the same region to `config/injury-preference.v1.yaml` with its demand weights. The
   preference loader refuses a region present in the signal config but missing there, so a new
   region cannot silently skip the soft preference.
3. Log against it: `strength-coach symptom --region <name> --level <0-3>`. What to
   write in `settled`, and which reading ends a flare, is in
   [SYMPTOM-LOGGING.md](SYMPTOM-LOGGING.md).
4. If the region needs a movement the taxonomy cannot express, add the property to the
   taxonomy (and document it in [DATA-MODEL.md](../architecture/DATA-MODEL.md)), not a special case in code.

How to change an existing mapping — which clause to use, what a pattern/flag/id change does to
this signal and to the local deload, and how to verify it — is
[INJURY-CONFIG.md](../../guides/INJURY-CONFIG.md).

### Per-region policy

Every region is in the signal and in the local deload, and `policy` is how either is taken
out for one region without a code change (`DEC-SYMPTOM-06`):

- `signal: false` removes the region from `compute()`: no `RegionSignal`, no load ceiling,
  no exercise-selection penalty and no review certificate. It still logs, and the local deload
  still reads its links.
- `deload: false` keeps the signal but never lets the region ease a prescription.

Both flags are read where the signal is built, so a disabled region stays selectable in the
CLI and the web form. A region with no `policy` block defaults to `true/true`; a region with
either flag on needs `links`, and the config refuses to load if it does not have them.

`attribution_lookback_days` is a top-level capture window for optional symptom attribution;
it applies to every region and is not a recovery threshold.

An unknown `--region` is rejected with the list of configured regions: a typo must not create
a silent region that never loads.

---

## 7. What would change this design

- Enough returns to estimate **per-region tolerance curves** from the athlete's own data,
  instead of fixed steps (the same logic as ROADMAP §4.12 for gap arithmetic).
- A symptom input that records **which movement** provoked the symptoms, which would replace
  the exposure map with a direct attribution.
- A validated per-region scale (the current 0-3 is the athlete's, and the 24-48 h settlement
  question is the only timing information).
- Evidence that a specific loading pattern is protective or harmful for a region; today the
  link is mechanical, and the app should not be read as claiming more.

---

The prescription uses this signal as a **ceiling**, never an average: nothing can raise a lift
above its region's injury status. It is applied on **every** prescription, not only on days with
a numeric readiness score (`DEC-INJURY-04`), so a flaring non-back region caps its lifts rather
than only warning. Readiness was retired on 2026-12-06 (`DEC-READINESS-25`), so the ceiling now
stands on its own rather than being one input to a score. The low back is excluded because
`MOD-BACK-001` owns that flare; the advisory warning for a flaring region excludes it for the same
reason.

## Related

- **Decisions:** [DECISIONS.md](../decisions/DECISIONS.md) — `DEC-INJURY-01` to `DEC-INJURY-07` (exposure
  model, the recovery certificate, verification, attribution and the flare-only ceiling),
  `DEC-SYMPTOM-03` (regions stay separate), `DEC-SYMPTOM-05` (characters are description),
  `DEC-SYMPTOM-06` (per-region policy), `DEC-BACKSIGNAL-01` (rest earns no credit).
- **Open questions:** [OPEN-QUESTIONS.md](../reference/OPEN-QUESTIONS.md) — Q25 (settlement) is closed by
  `DEC-SYMPTOM-04`; per-region recovery windows remain assumptions, not findings.
- **Roadmap:** [ROADMAP.md](../../../ROADMAP.md) §4.7 (injury signal).
- **Symptom input:** [SYMPTOM-LOGGING.md](SYMPTOM-LOGGING.md) — the scale, the flare rule and
  what to log when it settles.
- **Schema:** [DATA-MODEL.md](../architecture/DATA-MODEL.md) §11.5–11.7 — `symptom_log`, `symptom_character`
  and the region policy flags.
- **Configuration:** `config/injuries.v1.yaml` (regions, links, windows, policy).

# INJURY CONFIG — changing which lifts load a region

`config/injuries.v1.yaml` is the **only** place that says which exercises load a region. No
module knows that a squat loads the knee: the signal, the load ceiling, exercise selection
and the local deload all read this file. If a mapping is wrong, the fix is here — not in code.

This page is the how-to. The behaviour those mappings feed is in
[INJURY-SIGNAL.md](../technical/readiness/INJURY-SIGNAL.md); the readings they consume are in
[SYMPTOM-LOGGING.md](../technical/readiness/SYMPTOM-LOGGING.md).

## 1. What the file controls

| key | read by | effect |
|---|---|---|
| `regions.<id>.label` | CLI, API, UI | display name only; the id never changes |
| `links.direct` | signal + deload | `load_weights.direct` per working set (**2** as shipped) |
| `links.indirect` | signal + deload | `load_weights.indirect` per working set (**1** as shipped) |
| `links.irritants` | selection only | excluded at any active reading; **no** weight, never exposure |
| `min_session_load` | signal + deload | weighted sets a session needs to count as an exposure (default 2) |
| `base_symptom_free_days` etc. | signal | recovery window and tolerated-session requirement |
| `max_entry_age_days` | signal + deload | a reading older than this cannot speak for today |
| `policy.signal` | signal | `false` removes the region from the signal (no ceiling, no selection penalty, no review certificate) |
| `policy.deload` | deload | `false` keeps the region out of the local reactive deload |
| `policy.attribution_scope` | deload | **Required** boolean; `false` keeps the region map (attribution never narrows its scope); `low_back` ships `false`. Editable per region in Settings; read by both paths; controls only narrowing |
| `load_weights.direct` / `.indirect` | signal + deload | exposure weight per working set (YAML-only: changing them redefines what a loaded session is) |
| `policy.back_flare` | back-flare stage + resolver | marks the one region whose readings drive the back-flare hold/dose; exactly one region must carry it. The generic load ceiling also skips this region, so every path treats it as owned by MOD-BACK-001. The profile override moves the Rust resolver only; flag-off Python keeps its fixed `low_back` behavior |
| `load_ceiling.direct` / `.indirect` | load ceiling | load cap while a linked region is active (Athlete Profile overridable on both paths) |
| `flare_severity.mild_max_level` / `.full_min_level` | severity derivation | contiguous mild/full boundary on the 0-3 symptom scale. The profile override applies to the Rust resolver only; flag-off Python uses this YAML value |

The structural keys above are validated fail-fast at load and are also editable in the web
UI (Settings → Injuries, guarded safety with help text); YAML holds the defaults. The
load-ceiling values apply to both prescription paths; the `flare_severity` boundary and
`policy.back_flare` region overrides apply to the Rust resolver path only — flag-off
Python keeps the YAML boundary and its fixed `low_back` back-flare semantics. There is no
separate ceiling-exclusion list: the generic ceiling skips the `policy.back_flare` region
(the Rust core uses the effective `flare_policy.back_region`). The region links themselves
remain YAML-only. Nothing else reads the file. A region with both consumers off is
recorded and displayed but changes no prescription.

## 2. How a lift is matched

`ExerciseLink.matches` ORs four kinds of clause:

```yaml
direct:
  patterns: [squat, knee_extension]      # taxonomy pattern of the exercise
  muscles: [erectors]                    # primary muscles
  flags: [high_fatigue_spinal]           # boolean key on the taxonomy entity
  exercises: [ssb_squat, front_squat]    # canonical exercise ids
```

- `patterns`, `muscles` and `flags` are **validated at load time**. A typo aborts the config
  with the unknown name, because a pattern that matches nothing would read as "no exposure".
- `exercises` ids are validated too: an id that is not in
  `config/exercises/taxonomy.v1.yaml` aborts the load.
- All four are ORed. `direct` wins over `indirect`; a lift that matches both is counted once,
  as direct.
- `irritants` uses the same matcher and the same validation, but it is not a load link and
  `weight()` ignores it. A lift that matches both a load clause and `irritants` is still a load
  exposure; the irritant clause only adds the exclusion.

A session is an **exposure** for the region when `sum(working sets × weight) >= min_session_load`
over that date. On the default of 2, one direct set or two indirect sets is enough.

## 3. Worked changes

### 3.1 A lift should count as direct, not indirect

Move the pattern (or add the id) from `indirect` to `direct`:

```yaml
  core:
    indirect:
      patterns: [squat, squat_unilateral, hinge, hinge_unilateral, carry]   # before
```

→ remove `squat` from `indirect` and put it under `direct`. Effect: a squat becomes a core
exposure by itself (weight 2), and — if the signal is on — a core flare now caps squats at 50%
rather than 60%.

### 3.2 Stop a region reacting to a whole family

Delete the pattern from both blocks. Example: a core reading should not touch squats at all:

```yaml
  core:
    direct:
      patterns: [core, core_flexion, core_anti_extension, core_stability, core_isometric]
    indirect:
      patterns: [carry, horizontal_push_bw]     # squat and hinge removed
```

Effect: 65 mapped lifts drop to 14, and the local deload can no longer cut a squat because of
a core symptom. This is the shipped mapping (`DEC-INJURY-08`); the count is pinned in
`tests/test_injury_signal.py`, so change both or neither.

### 3.3 Name specific lifts instead of a family

Grip is a property of the exercise, not of the movement shape, so the forearm region names its
lifts:

```yaml
  forearm:
    direct:
      patterns: [horizontal_pull, vertical_pull, carry]
      exercises: [trap_bar_deadlift, conventional_deadlift, rdl, shoulder_shrugs]
```

Add or remove ids to change the set. Prefer this over a new flag when only a handful of lifts
need the link.

The named ids here are deadlift and shrug variants, which the `horizontal_pull` and
`vertical_pull` patterns do **not** match: the list adds heavy-grip hinge work, it does not
duplicate the pulls. Removing the patterns to "de-duplicate" would drop every row and pull-up
from the region.

### 3.4 Prefer a flag when the property is not the pattern

If a property cuts across patterns and the taxonomy does not express it yet, add a boolean to
the taxonomy entities and reference it:

```yaml
# config/exercises/taxonomy.v1.yaml, on the lift
  conventional_deadlift:
    grip_intensive: true
```

```yaml
# config/injuries.v1.yaml
  forearm:
    direct:
      flags: [grip_intensive]
```

That is the right shape when the property is "how it is held", not "what the movement is".
It also means future lifts need only the flag, not a config edit in two files.

### 3.5 Add a region

```yaml
  ankle:
    label: "Ankle"
    policy: {signal: true, deload: true}
    links:
      direct: {patterns: [plantar_flexion]}
```

Checklist: the id is new and lowercase; every pattern/flag/muscle/id exists; the label is what
you want the CLI and UI to print; and the same region exists in
`config/injury-preference.v1.yaml` with its demand weights — the preference loader refuses an
unmapped region rather than silently skipping the soft ranking. There is no migration — regions
are config, not schema.

### 3.6 Take one consumer off a region

```yaml
  core:
    policy: {signal: false, deload: true}
```

`signal: false` keeps logging and the local deload but removes the load ceiling, the selection
penalty and the review certificate. `deload: false` keeps everything except the local deload.
Both off means the region is record-only.

### 3.7 Change the local deload's trigger and scope

`config/deload.v1.yaml`:

```yaml
reactive:
  consecutive_flares: 2      # per-region flaring exposures needed (spinal has its own weeks)
  local:
    enabled: true
    scope: attributed        # attributed (default) or mapped
    lookback_days: 21        # how far back an exposure still counts
    scope_confidences: [likely, strong]  # confidences that may narrow the scope
```

These four local knobs are also profile settings with web UI editors
(Settings → Deload); the YAML values are the defaults. The scheduled
deload always anchors on the declared block start — there is no
anchor-free schedule switch.

Set `local.enabled: false` to stop every regional deload without touching the per-region
policy. The spinal trigger is unaffected as a trigger, but it now reduces only the
high-fatigue spinal lifts that compose the weekly cost; the full-session consecutive-flare
trigger is retired (`DEC-PROGRAMME-16`).
`scope: attributed` narrows a regional deload to the lift(s) recorded on the qualifying flare
readings; `scope: mapped` keeps the region map. See `INJURY-SIGNAL.md` §4.7 and
`DEC-PROGRAMME-15`.

### 3.8 A lift provokes a region without loading it

Some lifts irritate a region by **position** while the region is not the loaded tissue. The
low-bar competition squat does not train the shoulder, but the bar sits on the posterior
shoulder in a setup that needs shoulder extension and external rotation, so the position — not
the weight — is the problem. A load link cannot express that: claiming `direct` would make
every squat session count as shoulder exposure.

There is **no UI editor** for this relationship. The Athlete → Injury table *shows* it
(`provoked by`) so the athlete can see why a lift disappeared, but adding or removing one is a
config change in `config/injuries.v1.yaml`.

#### Adding one

1. **Find the canonical id.** The display name is not the id, and "low bar squat" is not an id
   at all — the low-bar lift is `competition_squat`:

   ```bash
   strength-coach exercise list | grep -i squat
   ```

2. **Add or extend `links.irritants` under the region:**

   ```yaml
   shoulder:
     links:
       direct:   {patterns: [horizontal_push, ...]}
       indirect: {patterns: [horizontal_pull, ...]}
       irritants: {exercises: [competition_squat]}   # same four selectors as the load clauses
   ```

   The four selectors are the ones in §2 (`patterns`, `muscles`, `flags`, `exercises`) and are
   ORed, so several lifts go in one `exercises` list. `patterns` works too, but a pattern covers
   the whole family: `patterns: [squat]` would exclude every squat variant, which is rarely what
   "the low-bar one hurts" means.

3. **Validate.** Any unknown id, pattern, muscle or flag aborts the load with the offending name.
   That is deliberate — a typo would otherwise read as "nothing provokes this region".

   ```bash
   strength-coach injury --region shoulder --show
   ```

   prints `shoulder loads (...)` and, when configured, `shoulder provokes (1): competition_squat`.

4. **Check the effect.** The exclusion applies while the region's latest reading is `active`:

   ```bash
   strength-coach symptom --region shoulder --level 1 --timing pre_session
   strength-coach state            # each region, with "provoked by" under its status
   ```

Effect: while the shoulder is `active` — level 1 included — `competition_squat` is excluded
from selection and availability. It adds **no** weight, so no shoulder load, no tolerated-session
evidence and no deload scope. The Athlete → Injury table shows it as `provoked by`, the CLI
prints it the same way, and the region payload carries `irritant_exercises`.

#### Three ways this goes wrong

- **Using the display name.** `Low Bar Squat` is not an id; the load fails with
  `unknown exercises ['Low Bar Squat']`.
- **Filing it under `direct` "so it gets excluded".** That is a different, false claim: every
  squat session then counts as shoulder load, earns shoulder tolerated-session evidence, enters
  the shoulder deload scope, and a full shoulder flare deletes the squat. The exclusion is no
  stronger than the irritant one — it is the same exclusion plus a wrong exposure record.
- **Expecting it to fire on a clean reading.** An irritant is excluded at any `active` reading
  and at no other status. With no recent reading the region is `unknown` or `insufficient`
  and nothing is excluded.

#### Choosing the right clause

Use `direct`/`indirect` when the lift actually loads the region. Use `irritants` when it only
provokes it. Use an **athlete constraint** (Athlete → Add constraint, `kind: contraindication`,
`severity: hard_exclude`, `forbidden_exercises: [competition_squat]`) instead when the lift must
be excluded **regardless of symptom state** — a constraint is a standing veto, while an irritant
follows the region's status.

An irritants-only region validates, because forcing a loading link would demand an exposure
claim the athlete does not have (`DEC-INJURY-10`). It can only ever report a flare or plain
`monitoring`: with no exposure there is nothing to earn the review certificate from.

## 4. Verifying a change

```bash
strength-coach injury                     # every region: policy, status, mapped-lift count
strength-coach injury --region core --show  # the exact ids the region loads and provokes
strength-coach deload status --date 2026-11-28  # what a regional deload would do today
strength-coach symptom --show             # the readings those mappings consume
```

Then the focused tests:

```bash
./check.sh --files config/injuries.v1.yaml config/deload.v1.yaml
```

`tests/test_injury_signal.py` pins the shipped policy matrix and rejects unknown
patterns/flags/muscles/ids; `tests/test_irritant_links.py` pins the provocation rules — excluded
at level 1, absent from the load map, absent from the client's load payload; `tests/test_deload_local.py`
covers the regional trigger and the reducer's scope.

## 5. What a mapping change can move

- **Lifted count.** `injury --region <id>` before and after. A region that suddenly matches 60
  lifts will cap or deload most of a session.
- **The ceiling.** If `policy.signal` is on, a flaring region caps its direct links at 50% and
  its indirect links at 60% (`DEC-INJURY-04`, `DEC-INJURY-07`).
- **The deload scope.** A local deload reduces only the mapped exercises — or, when
  `reactive.local.scope: attributed` and a usable attribution exists, only the lift(s) the
  athlete attributed on the qualifying flare readings. The rest of the prescription stays
  byte-identical (`DEC-PROGRAMME-15`, `INJURY-SIGNAL.md` §4.7).
- **The review prompt.** A flaring region gets its own review task; the linked count appears in
  it.
- **Whether pressing counts as an elbow exposure.** `biceps` maps pressing as *indirect*
  (`DEC-INJURY-08`). Indirect carries weight 1 rather than 2, but it still puts pressing days
  in the region's deload scope: a biceps/elbow flare will ease bench and overhead work. That is
  intended — pressing loads the elbow — and it is the reason the pattern list lives in config
  rather than in code.

Two rules of thumb: keep `indirect` for "loaded but not the limiting tissue", and prefer the
narrowest clause that names the lifts you mean. Broad indirect links are how one reading ends
up touching half the catalogue.

## 6. Before you commit a mapping change

1. `strength-coach injury --region <id> --show` — does the lift list look right?
2. Does the change belong in `direct`, `indirect` or `irritants`? Direct changes the ceiling
   and the deload weight; indirect is a gentler claim; `irritants` is a different axis
   altogether and must not be used to mean "loads it a little".
3. Did you keep the region's id and label stable? History and the API key off the id.
4. If you added a pattern or flag, is it in the taxonomy and documented in
   [DATA-MODEL.md](../technical/architecture/DATA-MODEL.md)?
5. Run the focused tests, then `./check.sh`.

## Related

- **Decisions:** [DECISIONS.md](../technical/decisions/DECISIONS.md) — `DEC-INJURY-01` to `DEC-INJURY-07` (exposure
  model, ceiling, verification), `DEC-SYMPTOM-03` (regions stay separate), `DEC-SYMPTOM-06`
  (per-region policy), `DEC-PROGRAMME-14` (local deload).
- **Open questions:** [OPEN-QUESTIONS.md](../technical/reference/OPEN-QUESTIONS.md) — per-region recovery windows and
  the two-exposure trigger remain assumptions, not findings.
- **Roadmap:** [ROADMAP.md](../../ROADMAP.md) §4.7 (injury signal).
- **Signal behaviour:** [INJURY-SIGNAL.md](../technical/readiness/INJURY-SIGNAL.md) — statuses, tolerated loading, the
  recovery certificate.
- **Readings:** [SYMPTOM-LOGGING.md](../technical/readiness/SYMPTOM-LOGGING.md) — the scale, characters and sides.
- **Schema:** [DATA-MODEL.md](../technical/architecture/DATA-MODEL.md) §11.5–11.7.

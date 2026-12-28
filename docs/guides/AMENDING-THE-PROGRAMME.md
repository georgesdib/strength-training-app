# Amending the programme — user guide

This guide explains how to make a deliberate change to the programme: which exercises fill a
session, how many accessory sets they receive, and the weekly volume targets behind them.

It is **not** the automatic adaptation the app already performs. Deloads, continuity,
injury constraints and the exposure trim are rules that act on the current prescription; they are
not programme edits. Use this guide when you want to change the blueprint itself.

Two routes are available:

- **Web UI (recommended):** edit the session templates, the Volume budget panel and the
  exercise catalogue.
- **Repository config (maintainer):** edit the YAML and regenerate the checked-in outputs.

Either way, completed workouts and existing prescriptions are not rewritten. A template change
clears the template cache, so the next prescription built after the save uses the new blueprint.
A volume change follows the settings-profile effective date.

## 1. What can be changed

The programme is the four session templates in
`config/templates/session-types.v1.yaml` (see the [Session templates — field guide](SESSION-TEMPLATES.md))
plus the volume policy. The four session identities are fixed:

- Squat
- Hinge
- Bench + squat
- Bench + hinge

Within a session you can change:

- the slot order;
- the collection a slot draws from, its `default_exercise` and its `role`;
- `sets`;
- the `reps` range;
- the `rir` window;
- `rest_s`;
- `essential` (whether the slot survives minimum-session and volume trimming);
- power work and its `quality_stop`;
- `load_source`;

Outside the template, `Settings → Volume budget` controls weekly targets, session caps, floors,
landmarks, drop and compensation. The resolver policy is in `Settings → Resolver`; its candidate
collection memberships, candidate order and comparability classes are edited on the
**Exercises** tab (§2.5); which collection a slot uses is edited in the session template.

**Accessory** here means a slot with `essential: false`. Power slots are also
`essential: false` but are not accessories; leave them alone unless you mean to change the power
work. The erector, knee-flexion, core and press/row/pull slots are the accessory work this guide
is about.

What this guide does **not** change: exercise identity and history, the constitution and safety
rules, the four session types, or loads, RIR and velocity targets calculated by Python.

## 2. Route A — the web UI

### 2.1 Edit the session template

1. Open **Exercises → Session templates**.
2. Choose **Edit templates**. The panel exposes the session YAML.
3. Make a small edit:
   - **less volume:** change an accessory `sets: 3` to `sets: 2`;
   - **fewer exercises:** delete the whole `- id: accessory_* ...` block;
   - **different fixed exercise:** change `default_exercise:` (must be a member of the
     slot's collection; this does not change resolver candidates);
   - **different candidates:** point `collection:` at another collection whose role agrees
     with the slot `role`, or edit collection membership (§2.5).
4. Save. The whole document is validated first. Validation checks the schema, all four session
   types, exercise ids, unique slot ids, the RIR/power rules, at least one essential slot per
   session, exactly one `primary`-role slot per session, a positive time cap, and every
   collection reference (the collection exists, its role agrees with the slot, and
   `default_exercise` is a member). An unknown exercise or collection, or a malformed slot,
   is rejected.
5. A rejected save leaves the current file untouched. A successful save writes atomically and
   keeps the last 20 timestamped backups in `data/template-backups/`.
6. A successful save starts the automatic background refresh of
   [`STRENGTH-PROGRAM-REVIEW.md`](../technical/features/STRENGTH-PROGRAM-REVIEW.md) and the generated example in
   [`WORKOUT-GENERATION.md`](../technical/methodology/WORKOUT-GENERATION.md). **Refresh programme summary**
   remains available as a manual retry if the status still says stale.
7. If the change was a mistake, **Restore last backup** backs up the current file first, validates
   the backup, then restores it.

The edit applies to new prescriptions. A workout that has already started keeps its frozen plan.

### 2.2 Reduce accessories safely

Reducing `sets` is the safest change: the exercises keep their movement coverage, and only the
dose moves.

Deleting a slot is a programme decision, not a cosmetic edit. If the resolver is enabled, the
session must still cover its `required_patterns`; otherwise the resolver can fail with “no
feasible assignment”. The defaults are:

| Session | Required patterns |
|---|---|
| Squat | squat, horizontal_push, horizontal_pull, erector_extension, knee_flexion, core_anti_extension |
| Hinge | hinge, horizontal_push, vertical_pull, horizontal_pull, squat_unilateral, knee_flexion |
| Bench + squat | horizontal_push, squat, horizontal_pull, vertical_push, core_anti_extension |
| Bench + hinge | horizontal_push, hinge, vertical_pull, horizontal_pull, vertical_push, core_flexion |

If the slot you delete was the only cover for a pattern, either keep another slot for it or remove
that pattern from `required_patterns` in **Settings → Resolver**. The Resolver panel edits the
validated policy YAML; the template editor does not.

The hinge accessories `accessory_hinge_unilateral` and `accessory_hip_extension` are not tied
to a required pattern, so removing either is the least disruptive whole-slot deletion. Removing a
row, pull-up, knee-flexion, core or vertical-press slot normally needs a `required_patterns`
change.

With the resolver off, exercise selection follows the fixed template exactly and there is no
required-pattern check; deload and volume modifiers still apply. Minimum-session
fitting removes non-essential work first, so a session with fewer accessories may be harder to
fit into 30 or 45 minutes; check the Workflow preview.

### 2.3 Check the volume budget

Reducing accessories lowers planned weekly sets. The volume budget may react:

- **Under-MEV progression** can add one accessory set when a pattern has been below MEV for the
  configured number of weeks.
- **Compensation** can move volume to an under-target group in a dropped or filled session.
- **Drop / volume fill** can replace a filled session with a smaller session that still contains
  accessory slots.

If you want the template to be the final word, turn the volume budget off in **State → Edit
profile** (the panel shows the effective value). Otherwise update the targets in
**Settings → Volume budget** so the new dose is the intended one.

The precedence is **profile override → local overlay → committed config → code default**. A
profile value wins over `config/volume.v1.yaml`. Saving the panel appends a settings-profile
version; weekly targets, caps and landmarks need the typed `VOLUME` confirmation. The panel
derives its totals from the per-group rows, so update the rows rather than a total.

The weekly target is pinned to the six-session template sum by
[`tests/test_volume_budget.py`](../../tests/test_volume_budget.py). If you edit the committed
template, update `weekly_target` and `weekly_target_effective` in `config/volume.v1.yaml` (see
the [Volume budget guide](VOLUME-BUDGET.md)) as well, or the test and the budget will disagree.

### 2.4 Preview before you commit to it

Open **Workflow → Preview** and select each session type you changed. Read the warnings, the
exercise list, the set counts and the time estimate. If the resolver is on, use the Resolver
preview; it is read-only until **Start**.

The **Programme** page is a forecast, not a promise. It uses the blueprint; the actual day's
prescription is rebuilt from current constraints and modifiers.

### 2.5 Edit the exercise catalogue and resolver candidates

The **Exercises** tab edits the judgement layer in `config/catalogue.v1.yaml`: which lifts can
fill a slot, their selection metadata, and the hints used to recognise imported sessions. It
does not edit sets, reps, RIR or rest — those are in **Exercises → Session templates** — and it
does not change any training rule.

Open a lift from **Exercises → Exercise catalogue**. The dialog contains:

- **Session roles** — `primary` and/or `support` checkboxes. These feed collection
  selectors: a lift is in a selector collection only when its pattern/family and session
  roles make the selector expand to exactly that collection's members. Session roles are
  distinct from **main lift** (tracked reference lift) and **primary compound** (heavy
  compound classification), which remain separate checkboxes.
- **Collections** — one row per membership, with a 1-based position inside that collection.
  Add a row for each existing collection the lift should be eligible for; remove the row to
  remove that membership. A lift in any collection must have all four tax ordinals.
  Membership makes the lift available to the resolver for slots referencing that collection;
  it does not program the lift in a session by itself. For a selector collection, saving
  fails unless the lift's pattern/session roles match the selector exactly — change them in
  the same save.
- **Load basis** — the implement/load family used by selection comparability.
- **Inference lists** — hints used only when importing or reconstructing history to infer the
  session type. They do not affect prescriptions or exercise selection. The singular `hinge_lift`
  remains hand-authored.

The **Exercises → Selection catalogue** sub-page lists every collection with its role,
selector (or **curated** when it has none), member count and the template slots that use it,
and has two editors:

- **Collection order** — choose an existing collection, move its members up or down, then
  **Save order**. Every member is explicit and movable; member order is the resolver
  candidate order. Add or remove membership in the exercise dialog. Order affects the
  resolver's deterministic candidate preference and tie-breaking, not the lift's quality,
  volume or load.
- **Comparability pairs** — classify two exercises as A (load-comparable, applied automatically),
  B (near-comparable, confirmation required) or C (different lift, never automatic). **Save pair**
  sets the pair; if the pair is already in another class it moves; **Remove pair** deletes it.
  The selected lift's own history still solves the load. Use this only when the default
  comparison between two lifts is wrong for your programme.

Which collection a slot draws from is **not** edited here: change the slot's `collection:`
(and `role:`/`default_exercise:` as needed) in **Exercises → Session templates**.

Saving any of these validates the names, rejects duplicate collections or an order that drops
or repeats a member, regenerates the derived catalogue files, and refreshes generated docs. A
rejected save leaves the source unchanged. The changes apply to new prescriptions and forecasts;
existing prescriptions and started workouts keep their frozen plans. Preview the affected
session in **Workflow → Preview** before relying on a change.

Creating, renaming or deleting a collection, changing a collection's role or selector, and
recording catalogue exceptions remain hand-authored in `config/catalogue.v1.yaml` and
`config/catalogue-exceptions.yaml`. Use Route B below for those, then regenerate the
catalogue files.

## 3. Route B — repository config

Use this when you are changing the checked-in defaults rather than one athlete's profile.

1. Edit `config/templates/session-types.v1.yaml` (field guide: [Session templates](SESSION-TEMPLATES.md)).
   Keep the four session types and their essential work. Use canonical ids only.
2. If you remove a slot that covered a required pattern, update `required_patterns` in
   `config/template-resolver.v1.yaml` (see [Resolver algorithm](../technical/methodology/RESOLVER-ALGORITHM.md)).
   Profile-backed scalar defaults (resolver, VBT and cardio) live in
   `config/settings-defaults.v1.yaml`; an existing profile override still wins.
3. If you changed the weekly dose, update `weekly_target` and `weekly_target_effective` in
   `config/volume.v1.yaml` (see [Volume budget guide](VOLUME-BUDGET.md)). The effective accounting
   is direct 1 plus configured indirect 0.25.
4. If you changed an exercise **collection**, edit `config/catalogue.v1.yaml` (see
   [Exercise collections](../technical/features/EXERCISE-VARIANTS.md)) and rebuild the derived
   files; collections themselves are consumed directly and are not generated. Do not edit the
   generated `selection-tax.v1.yaml` by hand. The **Exercises → Selection catalogue** sub-page
   edits comparability pairs and member order within existing collections through the same
   shared service, and the exercise dialog covers tax, session roles, multiple existing
   collections, load basis and inference lists. Collection definitions, roles and selectors
   remain hand-authored.
5. Regenerate the checked-in documentation:

   ```bash
   .venv/bin/python tools/programme_summary.py --write
   .venv/bin/python tools/workout_generation_example.py --write
   .venv/bin/python tools/build_catalogue.py --write   # only if catalogue collections changed
   ```

6. Update the tests that pin the programme:
   - the golden prescription fixture (`tests/test_golden_prescription.py`) when a shipped
     prescription changes;
   - `tests/test_volume_budget.py` when the weekly dose changes;
   - fixtures in `tests/test_prescribe.py`, `tests/test_web.py` and
     `tests/test_minimum_session.py` that name a removed exercise or slot.
7. Run:

   ```bash
   ./check.sh
   ./check.sh docs
   ./check.sh full   # before pushing
   ```

8. Commit in `strength-training-app` on `development`. No database migration is needed; new
   plans use the new template, old prescriptions keep their snapshot. Do not update the portfolio
   submodule pointers as part of an ordinary template change.

## 4. Worked examples

### Fewer accessory sets

Change `accessory_row` in the squat session from `sets: 3` to `sets: 2`, save, refresh the
programme summary, then open the squat preview. If the volume budget is on, reduce the
`horizontal_pull` weekly target by the matching amount or the budget may top the set back up.

### Remove a safe hinge accessory

Delete `accessory_hinge_unilateral` or `accessory_hip_extension` from the hinge session. Neither
is a required pattern. Set the matching `hinge_unilateral` or `hip_extension` values in `weekly_target` and
`weekly_target_effective` to zero, refresh the summary and preview the hinge session.

### Remove a required-pattern accessory

Deleting squat `accessory_knee_flexion` removes the session's only knee-flexion cover. Either keep
the slot, move the pattern to another slot, or remove `knee_flexion` from
`required_patterns.squat` in **Settings → Resolver**. Do the same for rows, pull-ups, core and
vertical press. A deleted required pattern is a deliberate coverage change, not a free deletion.

### Add an exercise

Add a slot with a canonical id, a `collection:` whose role agrees with the slot `role:`, an
optional `default_exercise:` from that collection, `sets`, a rep range, an RIR window and a
`load_source`. If it is accessory work, set `essential: false`. Save and validate. If the lift
has no load history, the preview will say so; do not invent a load.

## 5. Troubleshooting

**The save is rejected.** Read the validation message. Common causes are an unknown exercise id,
a duplicate slot id, missing RIR on non-power work, `quality_stop` on a non-power slot, no
essential slot, or a non-positive time cap. The previous file is still in place.

**The resolver says “no feasible assignment”.** A required pattern lost its only slot. Restore
the slot, add another slot that covers the pattern, or remove the pattern from
`required_patterns`, then preview again.

**The plan still shows the old sets.** Existing prescriptions and started workouts are frozen.
Build a new preview or start a new workout. If the programme summary still says stale after the
automatic refresh, use **Refresh programme summary**.

**An accessory came back.** Check the profile's volume budget. Under-MEV top-up, compensation or
drop/volume fill can add a set or slot. The profile wins over the committed config; update the
profile or turn the budget off.

**I need to undo the template change.** Use **Restore last backup** in the Session templates panel,
or restore the committed file and save again. Do not edit the database.

**I changed the exercise catalogue.** Collections are separate from the session template:
templates reference them by name. Edits made in the Exercises sub-pages regenerate the derived
catalogue files automatically, and collection membership itself takes effect for new
prescriptions without a rebuild. If you edited `config/catalogue.v1.yaml` by hand, still run
`tools/build_catalogue.py --write` so the generated tax/comparability files stay current.

## 6. Related documents

- [Session templates — field guide](SESSION-TEMPLATES.md) — every slot field and the validation
  rules.
- [Volume budget guide](VOLUME-BUDGET.md) — targets, caps, floors and profile precedence.
- [Resolver algorithm](../technical/methodology/RESOLVER-ALGORITHM.md) — collections, required patterns and the beam.
- [Dwell and rotation](../technical/methodology/DWELL-AND-ROTATION.md) — why the resolver repeats a lift.
- [Exercise collections](../technical/features/EXERCISE-VARIANTS.md) — collections, selectors and generated files.
- [How workout generation works](../technical/methodology/WORKOUT-GENERATION.md) — the pipeline from template to
  prescription.
- [User Guide](../../USER-GUIDE.md) — day-to-day use.

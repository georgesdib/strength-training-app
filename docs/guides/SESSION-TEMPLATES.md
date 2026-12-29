# Session templates — field guide

The session templates are the scheduling source of truth:
`config/templates/session-types.v1.yaml`. The deterministic engine builds each session from
one template. **Exercise `day_roles` are derived from this file**, not stored separately.

The local UI exposes the YAML in **Exercises → Session templates → Edit templates**. Saving
validates all four session types and every exercise id before writing. A rejected edit leaves
the current file untouched.

## Top level

```yaml
schema_version: "2.1.0"

session_types:
  squat: { ... }
  hinge: { ... }
  bench_squat: { ... }
  bench_hinge: { ... }
```

- **`schema_version`** — must be `2.1.0`; a mismatch fails loudly.
- **`session_types`** — exactly the four canonical types.
- Each type has a **`label`**, a required **`hinge_day`** boolean (PRG-SCHED-001: true means direct-erector work is refused that day) and a **`prescription`** block.

## Prescription block

```yaml
squat:
  label: "Squat emphasis"
  hinge_day: false
  prescription:
    slots:
      - id: squat_main
        collection: squat_main
        default_exercise: ssb_squat
        role: primary
        sets: 5
        reps: {low: 3, high: 5}
        rir: {low: 2, high: 3}
        rest_s: 180
        essential: true
        load_source: e1rm
```

- **`slots`** — ordered list of work items. Order is the session order.

## Slot fields

| field | meaning |
|---|---|
| `id` | stable slot identity within the session type; unique |
| `collection` | name of a collection in `config/catalogue.v1.yaml`; its derived members (pattern + session role) are the slot's resolver candidates |
| `default_exercise` | optional; one member of the collection, used by the fixed-template path and for display. The resolver ignores it: it grants no permission and does not affect candidate order |
| `role` | `primary`, `support`, `accessory` or `power`; must agree with the collection's role. Exactly one slot per session is `primary` — that slot is the main slot |
| `sets` | working sets |
| `reps.low`, `reps.high` | prescribed rep range |
| `rir.low`, `rir.high` | effort window; required for non-power work |
| `rest_s` | optional rest in seconds |
| `essential` | essential work is not removed by budget trimming or the minimum-session fallback |
| `load_source` | `e1rm`, `double_progression` or `bodyweight`; how the load is solved |
| `power` | optional; power work is quality-limited |
| `quality_stop` | required when `power: true`; replaces an RIR target |
| `flare` | optional `auto`, `hold_effort` or `erector_dose`; flare policy |

Power slots must **not** carry `rir`; use `power: true` and `quality_stop`. Non-power slots
must not carry `quality_stop`.

## Collections, defaults and day roles

Candidate membership is derived from **collections** (`config/catalogue.v1.yaml`), not
listed in the template or the collection. Each collection defines only a role and
`patterns`; an exercise belongs when its taxonomy `pattern` is listed and its taxonomy
`session_roles` contains the collection role (`primary`/`support`/`accessory`/`power`).
Exercises are never re-listed under a collection, and an exercise with no matching
`session_roles` entry is derived into no collection (so normal prescription never selects
it). Membership is stored in canonical order — pattern name, then exercise id — while the
resolver owns candidate ordering. For example `accessory_row` is
`role: accessory, patterns: [horizontal_pull]` and derives all horizontal-pull exercises
tagged `accessory` (including the half-kneeling cable row), while `power_jump` derives
box jump, broad jump, depth jumps and jump squats.

The slot's `default_exercise` is only the fixed-template/display choice; it may be omitted,
in which case the collection's first canonical member is used for that display/fixed path.
Changing it does not change what the resolver may pick or in what order. Main-slot detection
is by `role: primary`, never by comparing exercise ids. `session_roles` in the taxonomy is distinct from `main_lift`
(tracked reference lifts), `primary_compound` (heavy compound classification, which drives
top-set eligibility) and `essential` (slot retention under trimming).

The catalogue derives `day_roles` from collection membership: an exercise appears in a
session type if it is a member of a collection referenced by one of that session's slots (or
a slot default). The result is read-only in exercise details, is not stored in the taxonomy,
and changes immediately when templates or collections change.

## What changing a template changes

- session contents, order, sets/reps/RIR/rest;
- which exercises are scheduled and therefore their derived day roles;
- the time estimate and, through slot choices, the prescribed load;
- the programme summary digest.

It does **not** change exercise identity, history, volume targets or the constitution.

## Save, validation and recovery

- Saving validates the whole document first: schema, all four session types, slot
  parsing, RIR/power rules, load source, unique ids, at least one essential slot per session,
  positive time cap, exactly one `primary`-role slot per session, and `choose_one`
  references. The retired `exercise` / `exercise_variants` slot form is rejected.
- Collection references are validated against `config/catalogue.v1.yaml`: the collection
  must exist, its role must agree with the slot role, and `default_exercise` (when present)
  must be a member. Unknown exercise ids are rejected by the server.
- A rejected save leaves the current file untouched; the UI shows the validation message.
- A successful save writes atomically and keeps the last **20** timestamped backups in the
  git-ignored `data/template-backups/` directory.
- **Restore last backup** backs up the current file first, validates the backup, then restores it.
- After a save, the template cache is cleared; new prescriptions use the new template. Existing
  prescriptions are not rewritten.

## Tests, goldens and the programme summary

The UI edits runtime config; it never edits test code.

- `tests/test_golden_prescription.py` pins the shipped programme. A template change that alters
  a prescription will fail that test until the golden fixture is deliberately updated.
- `tests/test_engine_synthetic_template.py` exercises engine mechanics against a small
  synthetic template, independently of the shipped programme.
- `tests/test_session_types.py` holds the programme-invariant tests (push/row coverage,
  main-lift uniqueness, slot order).
- An intentional template change therefore needs a reviewed golden-fixture update; an
  unintended one should be restored from backup.

`docs/technical/features/STRENGTH-PROGRAM-REVIEW.md` and the worked example in
`docs/technical/methodology/WORKOUT-GENERATION.md` are generated from the templates. A
successful save (or backup restore) starts both refreshes automatically on a background thread;
**Refresh programme summary** remains a manual retry for the summary block. The refresh is
documentation only: golden fixtures and tests still need the reviewed update a template change
requires.

## Safety rules

- Keep the four session types and their core slots; removing essential work or a main lift is a
  programme decision, not a cosmetic edit.
- Do not invent exercise ids; validation rejects unknown ids.
- Preserve the power/quality-stop and flare rules.
- A template edit is a config change. It should be reviewed like a programme change, not applied
  casually mid-block.

## Related

- **Amending the programme:** [AMENDING-THE-PROGRAMME.md](AMENDING-THE-PROGRAMME.md) — user-facing steps, accessory reductions and the resolver/volume consequences
- **UI surface:** [UI-MAP.md](../technical/reference/UI-MAP.md)
- **Exercise collections:** [EXERCISE-VARIANTS.md](../technical/features/EXERCISE-VARIANTS.md)
- **Decisions:** [DECISIONS.md](../technical/decisions/DECISIONS.md)
- **Open questions:** [OPEN-QUESTIONS.md](../technical/reference/OPEN-QUESTIONS.md)
- **Roadmap:** [ROADMAP.md](../../ROADMAP.md)
- [Volume modulation](../archive/VOLUME-MODULATION-PLAN.md) — how prescribed sets feed the volume budget.
- [Methodology](../technical/methodology/METHODOLOGY.md) — change-control rules.

## choose_one groups, pattern enablement and volume keys

A `prescription.choose_one` mapping names groups of adjacent alternative slots;
exactly one alternative is emitted, with its own sets/reps/RIR/rest scheme:

```yaml
prescription:
  slots: [ ... ]
  choose_one:
    core: [core_anti_extension, core_isometric, core_flexion]
```

Group ids are unique, alternatives must exist, be adjacent in config order and
belong to at most one group. The resolver searches alternatives jointly; the
fixed-template path picks the first usable alternative. If none is usable the
group is skipped with a warning.

Fine patterns remain the history/analytics labels. `config/patterns.v1.yaml`
maps each pattern to an `enabled` flag and a `volume_key` (the volume
target key its sets count towards and role quality groups by; required for
every pattern, no code default) and carries an explicit
`power_patterns` list (Exercises → Patterns in the web UI). The panel shows
power policy read-only and edits `enabled` and `volume_key`. Collections list patterns
directly, so pattern metadata does not change membership. A disabled pattern is eligible nowhere; required coverage
for a disabled pattern is ignored with a warning, and a slot whose collection
members are all disabled is skipped. A pattern is shown as reachable when a
collection referenced by a template slot contains an exercise of that
pattern. The `power_patterns` list is the power-work policy: a pattern in it
is quality-limited (no RIR) wherever it is rebuilt, and the file's top-level
`quality_stop_default` is the stop-rule wording for power work outside a
template slot (template power slots carry their own per-slot wording).

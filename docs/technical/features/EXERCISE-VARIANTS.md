# Exercise variants — configuration

Variants are **configuration**, not code. A variant slot is a template slot with more than
one allowed canonical exercise; the engine picks one, and the shadow selector can rank them.

## 0. Web Exercises sub-pages

The web UI's **Exercises** area is split into four sub-pages: **Exercise catalogue**, **Patterns**,
**Selection catalogue** and **Session templates**. The catalogue sub-page shows every entity and edits
[`config/exercises/taxonomy.v1.yaml`](../../../config/exercises/taxonomy.v1.yaml) directly. The
editor is field-level and preserves comments around untouched fields; IDs are immutable. The
override file was merged into the taxonomy on 2026-12-25 and removed. The judgmental source
`config/catalogue.v1.yaml` (tax ordinals, candidate pools/order, slot mappings, comparability
membership and inference membership) is editable through the Exercises sub-pages: the exercise dialog
covers tax ordinals, any number of existing candidate pools with positions, a load-basis group
and list-valued inference membership for new and existing exercises; the Selection catalogue
sub-page edits session/slot-to-pool mappings, explicit comparability pairs and the order of
explicit members within existing pools, while family-derived candidates appear read-only in
their effective pattern-then-id order. The CLI exposes the same shared service through `exercise add` and
`exercise edit`, including repeatable pools and inference lists. Candidate-pool definitions
(create, rename, delete) and catalogue exceptions remain hand-authored.

### 0.1 What the Exercises UI can and cannot change

| Action | Web UI | CLI / API | Notes |
|---|---|---|---|
| Add a new taxonomy entity | Yes | `exercise set` / `exercise add` | `set` is taxonomy-only; `add` also handles catalogue entries |
| Amend an existing taxonomy entity | Yes | `exercise set` | display, log names, pattern, muscles, flags, VBT family, spinal cost and extra JSON |
| Rename or delete an exercise id | No | No | IDs are immutable because history is keyed by them. To stop selecting a lift, remove it from templates and candidate pools; its taxonomy entry and history remain |
| Add catalogue tax ordinals, candidate-pool memberships/positions, a load-basis group and inference lists for a new exercise | Yes | `exercise add` | all four tax ordinals are required with any candidate pool; the web form and CLI accept multiple existing pools and inference lists |
| Edit catalogue fields for an existing exercise | Yes for tax ordinals, multiple candidate-pool memberships/positions, the load-basis group and inference lists | API `POST /api/exercises` with `catalogue`; CLI `exercise edit` | each row is one pool membership; removing all rows removes all pool membership |
| Edit inference membership for an existing exercise | Yes | API `POST /api/exercises` with `catalogue`; CLI `exercise edit` | list-valued inference membership only; the singular `hinge_lift` reference remains hand-authored |
| Reorder exercises within an existing candidate pool | Yes, for explicit members, in the Selection catalogue sub-page | API `POST /api/catalogue/pools/order`; no CLI command | permutation of the explicit `exercises:` members only; family-derived candidates are shown but not movable, ordered by `(pattern, exercise_id)`; add or remove membership in the exercise dialog or edit `exercises`/`families` in YAML |
| Create, rename or delete candidate pools | No | No dedicated command | hand-authored in `config/catalogue.v1.yaml`; a deliberate scope choice |
| Edit the catalogue `slots:` mapping (session type/slot to pool) | Yes, in the Selection catalogue sub-page | API `POST /api/catalogue/slots`; no CLI command | validates an existing session and candidate pool; Session templates edit slot definitions, not this mapping |
| Edit comparability pairs | Yes, in the Selection catalogue sub-page | API `POST /api/catalogue/comparability`; no CLI command | setting a pair in another class moves it; A/B/C retain their apply policy |
| Edit catalogue exceptions | No | No dedicated command | hand-authored in `config/catalogue-exceptions.yaml`; stale `missing_tax` entries are removed automatically when tax is added |
| Add the exercise to a programmed session slot | Yes, in the separate Session templates editor | edit `config/templates/session-types.v1.yaml` | pool membership makes it resolver-reachable; the fixed-template path needs a template slot |
| Rate a demand dimension locally | Yes | `exercise demands set/clear` | only writes the local overlay; reviewed demand claims and evidence remain hand-authored |

## 1. Add the canonical exercise

[`config/exercises/taxonomy.v1.yaml`](../../../config/exercises/taxonomy.v1.yaml):

```yaml
  front_squat:
    display: "Front Squat"
    log_names: ["Front Squat"]
    pattern: squat
    main_lift: false
    primary_compound: true          # the RIR window applies
    programme_slot_of: ssb_squat    # informational: substitutes for SSB; a lift may also be
                                    # programmed directly in its own slot (DEC-PROGRAMME-08)
    vbt_family: squat
    loadable: true
    time_based: false
```

| property | why it matters |
|---|---|
| `log_names` | exact names resolved at import; add every spelling |
| `pattern` | selection family, injury links, regime-change grouping |
| `day_roles` | derived read-only from the session templates: the canonical session types (`squat`, `hinge`, `bench_squat`, `bench_hinge`) where the lift is programmed; not stored in taxonomy or overrides, and not used by scheduling (`DEC-SESSION-01`) |
| `primary_compound` | applies `PRG-RIR-001` |
| `bodyweight_type` | `load 0` is a real bodyweight load |
| `loadable` | external load is meaningful |
| `vbt_family` | VBT calibration family |
| `history_equivalent_of` | **only** for the same movement (e.g. back extension/hyperextension); it merges history and load |

Do not use `history_equivalent_of` for a different variant with different loads
(pull-up vs lat pulldown).

### 1.1 What a new id must touch (and what the generator does instead)

One id is referenced in about a dozen places. Judgment lives in one reviewable source,
[`config/catalogue.v1.yaml`](../../../config/catalogue.v1.yaml), and the list-shaped files are
generated from it. `python tools/catalogue.py` names every missing key in one pass, and
`tests/test_exercise_catalogue.py` fails on the same list.

For the common case use the shared add path instead of editing all of these by hand:

    strength-coach exercise add --id my_lift --json '{"display":"My Lift","log_names":["My Lift"],"pattern":"squat","primary_muscles":["quadriceps"],"loadable":true}' \
      --tax '{"axial":2,"systemic":2,"skill":1,"rom":2}' --pool squat_main:2 --load-basis barbell

The Exercises → **Exercise catalogue** sub-page's **Add exercise** form calls the same `exercise_add.add` service with tax,
any number of candidate-pool memberships/positions, a load-basis group and inference lists;
**Edit** uses `exercise_add.update` for the same fields, and `exercise edit` exposes that path
in the CLI. The Selection catalogue sub-page uses the shared service for slot mappings,
comparability pairs and member order within existing pools.
These paths write the taxonomy and the catalogue source atomically, regenerate the catalogue
outputs, and let the background docs worker refresh the generated docs. Exercise saves/adds,
session-template saves and generated-file refreshes serialise on one in-process config-write
lock and replace files atomically. If an add, edit or catalogue change fails after writing,
its rollback restores only files still holding exactly what it wrote (a concurrent edit is
preserved and named on the error) and regenerates the catalogue outputs from the restored
sources. The exercise is still not programmed until a session template or eligible pool
includes it; edit templates with the Session templates editor.

| Place | What it needs | Who writes it |
|---|---|---|
| `config/exercises/taxonomy.v1.yaml` | identity, log names, pattern, muscles, `vbt_family` | Web UI / CLI / hand |
| `config/exercises/demands.v1.yaml` | optional demand claims and evidence ids | hand |
| `config/templates/session-types.v1.yaml` | a slot, if the lift is programmed | hand |
| `config/rules/programme.v1.yaml` | explicit rule collections other than the taxonomy property scopes | hand |
| `config/catalogue.v1.yaml` | tax ordinals, candidate pools and their order, slot mappings, load basis, comparability pairs, inference membership | exercise dialog / Selection catalogue sub-page / CLI `exercise add` and `exercise edit`; hand for pool definitions and exceptions; see §0.1 |
| `config/selection-tax.v1.yaml` | axial/systemic/skill/rom ordinals | generated from the source (or a recorded exception) |
| `config/variants.v1.yaml` | candidate pools per session and slot | generated from the source |
| `config/templates/inference.v1.yaml`, `config/selection-comparability.v1.yaml` | inference lists, load-basis groups, explicit pairs | generated from the source |
| `config/resolver-role-quality.v1.yaml` | stimulus source metadata and rubric; the per-exercise rating is derived at runtime | hand |
| `docs/technical/features/EXERCISE-DEMANDS.md` | coverage block | generated |

    python tools/build_catalogue.py --write   # regenerate the generated files
    python tools/catalogue.py                 # semantic check; names the missing key
    ./check.sh docs                           # regenerate, then run the docs tests

Generated files carry a header and no inline rationale: the reasoning for a rank order or a
comparability class belongs in this document and the `DEC-CATALOGUE` decisions, where it is
reviewed once instead of being copied into a dozen list entries.

A gap that is deliberate - an id the programme cannot select, a lift with no tax ordinal yet -
is recorded with a reason in [`config/catalogue-exceptions.yaml`](../../../config/catalogue-exceptions.yaml).
A stale exception fails the check, so the file cannot rot.

## 2. Add it to a slot

[`config/templates/session-types.v1.yaml`](../../../config/templates/session-types.v1.yaml):

```yaml
        - id: squat_main
          exercise_variants: [ssb_squat, front_squat]
          sets: 4
          reps: {low: 3, high: 5}
          rir: {low: 2, high: 3}
          rest_s: 180
          essential: true
          load_source: e1rm
```

- `exercise` **or** `exercise_variants`, not both.
- every id must exist in the taxonomy;
- all variants share the slot’s sets/reps/RIR/rest;
- `essential: true` treats whichever is selected as essential work.
- `flare` is optional and belongs only to the back-symptom flare: `hold_effort` forces the
  RIR-hold branch on a non-essential item, `erector_dose` forces the direct-erector dose branch,
  and `auto` (the default) derives from the taxonomy and `essential`. It is not a general effort
  setting (`DEC-SPINE-07`).
- `quality_stop` is required for a `power: true` slot and forbidden otherwise. A power slot
  carries no `rir`; the stop rule is persisted on the item and shown instead of an RIR target
  (`DEC-POWER-02`).

The engine still chooses the most recently trained variant unless an explicit Apply selection
request is made. `select` and `GET /api/selection` rank all configured variants; only the
explicit apply path changes the prescription.

## 3. History caveat

Taxonomy changes apply to **future imports**. Existing `clean_set` rows keep the canonical id
they had at import. If a raw name was previously stored as `pattern:squat`, adding
`front_squat` will not relabel that history.

Options:

- use the existing canonical id instead of introducing a duplicate;
- `history_equivalent_of` only if it is genuinely the same movement;
- a deliberate re-resolution migration (not built);
- rebuild the database from exports in a fresh setup (loses marks/state).

## 4. Canonicalisation and history rewrite (2026-10-20)

All synthetic raw names in the current log were canonicalised: **114 new entities** were
generated from the log's `Main_Muscle`, `Mechanics`, `Force` and name semantics, and
`clean_set` identities were rewritten by migration `0014` (audit table `exercise_remap_log`,
**3,607** rows). The raw rows are untouched.

**Correction:** `Close Grip Pulldown` was initially reused as `lat_pulldown`; it is a grip
variant with different leverage/load, so migration `0015` split it into
`close_grip_pulldown` (**15** rows) and added it to the pull-slot candidates. The same principle
applies to `Bench Press (medium grip)`, which remains its own entity.

**Later split (2026-11-14):** `Side Plank` and `Chinese Plank` were pooled into `plank`. They
are different movements — a trunk hold and a **hip-extension** hold — so migration `0060` split
them into `side_plank` (**99** rows) and `chinese_plank` (**61** rows), leaving **43** rows on
`plank` (`DEC-VARIANT-04`; its pattern/muscle clause corrected by `DEC-VARIANT-05`).
`chinese_plank` keeps `pattern: hip_extension` with glute primary muscles; `plank` is
`core_isometric` with `[abs]`; all three still record seconds in `Reps_Done`. The split is
recorded in `exercise_remap_log` like the earlier rewrites, and pattern is read at run time, so
no second migration is needed for the correction.

**Later split and merge (2026-11-22):** `split_squat` was split into `split_squat` (rear foot
down) and `bulgarian_split_squat` (rear foot elevated), and `bench_press_wide_grip` was retired
into `bench_press`. Migration `0075` rewrote the affected `clean_set` rows with the same audit
trail, so each lift now keeps its own history instead of one pooled set — the split needed it
because a pooled e1RM reads the elevated version as the same load, and the merge needed it
because the retired id could no longer accumulate anything (`DEC-VARIANT-06`).

**Exceptions preserved:**

- `Competition Deadlift` keeps date-scoped sumo/trap-bar resolution; no blanket rewrite.
- `Hyperextensions` keeps its own id and remains `history_equivalent_of: back_extension`.

The generated mapping is kept for audit at [`config/variants.mapping.yaml`](../../../config/variants.mapping.yaml).
A pre-migration database backup was made at `data/coach.db.pre-variant-20261020` (git-ignored).

[`config/variants.v1.yaml`](../../../config/variants.v1.yaml) lists the squat/bench/pull variants as
selection candidates. Its top-level keys are the four session types — `squat`, `hinge`,
`bench_squat`, `bench_hinge`; the older `A`/`B`/`C` keys were removed on 2026-11-01. The
template still decides the default prescription; ticking **Apply selection** in the Workflow
preview (or `run --apply-selection`) applies at most one substitution per slot and re-solves the
load from the selected lift (`MOD-SELECT-001`).

## 4a. Ratios are not weakness

A ratio between variant e1RMs is a relative performance profile, not a muscle diagnosis. See
[PARENT-VARIANT-WEAKNESS-EVIDENCE.md](PARENT-VARIANT-WEAKNESS-EVIDENCE.md); do not use a ratio
to auto-select a lift or infer injury risk.

## 5. Selection tuning

[`config/selection.v1.yaml`](../../../config/selection.v1.yaml) holds the weights and rotation
window. The selector uses readiness, recent stress, rotation, suitability preference and the
fitness-fatigue state. The model is **cached per database version** (file mtime/size), so the
selector does not pay the fit cost on every request. Selection comparability is implemented as A/B/C classes
(`DEC-SELECT-03`); see [SELECTION-COMPARABILITY.md](SELECTION-COMPARABILITY.md). Symptom and
stress/readiness suggestions add tax metadata and a trigger, but remain explicit; see
[READINESS-EXERCISE-SELECTION-PLAN.md](../../archive/readiness/READINESS-EXERCISE-SELECTION-PLAN.md). Per-exercise preference comes from Athlete
suitability, not config.

## 6. Validation checklist

- [ ] canonical entity resolves: `strength-coach state` or a fresh import;
- [ ] new variant has history (or accept that it starts at no history);
- [ ] template parses: `strength-coach select --date YYYY-MM-DD --session-type T`;
- [ ] golden/rep-range tests updated if the template changed;
- [ ] server restarted.

## Related

- **How to use it:** [Amending the programme](../../guides/AMENDING-THE-PROGRAMME.md) §2.5
- **UI surface:** [UI-MAP.md](../reference/UI-MAP.md)
- **Evidence:** [REFERENCES.md](../reference/REFERENCES.md)
- **Decisions:** [DECISIONS.md](../decisions/DECISIONS.md)
- **Open questions:** [OPEN-QUESTIONS.md](../reference/OPEN-QUESTIONS.md)
- **Roadmap:** [ROADMAP.md](../../../ROADMAP.md)

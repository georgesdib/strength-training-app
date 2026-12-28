# EXERCISE DEMANDS — companion demand catalogue

**Status:** Phase 1 populated 2026-10-28, when **28 of the 63 reachable ids were rated**; the four
in-scope dimensions cover them at 55.6 %, `systemic` is 0 % and `eccentric_damage` 1.6 % (the
Nordic curl only). Two claims are `supported` (sumo axial loading, Nordic eccentric damage);
the rest are `provisional` expert classification. The validator, coverage report and tests
live in `strength_coach/features/demands.py`, `tools/demands_report.py` and
`tests/test_demands.py`.

**Amendment 2026-10-31:** `broad_jump` and `medicine_ball_chest_pass` were added as canonical
power exercises. The shipped catalogue is now reachable over 65 ids and still rates 28; the
coverage figures above are the 2026-10-28 snapshot. Local demand ratings may include both new
exercises without changing the reviewed file.

**Amendment 2026-11-22:** `bulgarian_split_squat` was split out of `split_squat` and rated, and
`bench_press_wide_grip` was merged into `bench_press` (`DEC-VARIANT-06`). The catalogue now
rates **29 of the 65 reachable ids** (55.4 % on the four in-scope dimensions); three claims are
`supported` — sumo axial loading, Nordic eccentric damage, and the Bulgarian split squat's
local-muscular demand, which cites Arakawa 2023 and Mausehund 2019. The wide-grip bench needed no
new claim: it resolves to `bench_press` and inherits the bench profile.

**Amendment 2026-12-18:** the former local demand overlay was promoted into the shipped file,
adding 38 profiles and the competition-squat systemic claim. The catalogue rates **65 of 67
reachable ids**; the two unrated ids and three unreachable-rated exceptions are recorded below.

**Amendment 2026-12-25:** the issue-#72 provisional profiles were reviewed. The all-1 selection
tax entries were replaced with exercise-specific ordinals, the issued demand levels were
adjusted to the dimension rubrics, and the loaded carry trunk-stability claim was added with
EMG evidence (`EV-ELLESTAD-2024`). Most issue-#72 claims remain provisional expert
classification; the supported-claim count below increases by one.

**Why a companion file, not new taxonomy fields.** The taxonomy is exercise *identity*
(patterns, muscles, loadability, history equivalence). Demand profiles are a separate,
reviewable body of claims with provenance that changes on a different cadence. Keeping them in
`config/exercises/demands.v1.yaml`, keyed by canonical id, avoids touching 140 identity
entries, keeps the evidence table in one place, and gives the whole catalogue a single digest
that a prescription can cite. The taxonomy stays the source of identity; this file is the
source of demand claims. Adding an exercise still means editing the taxonomy, not Python.

## 1. Dimensions

Six dimensions are allowed; four are in scope for decisions. Each is independent and has its
**own** meaning of low/moderate/high — the categories are deliberately not interchangeable.

| key | in scope | what it describes | explicitly not |
|---|---|---|---|
| `axial_spinal` | yes | compressive/shear demand on the trunk and spine from the exercise's typical loading, independent of the prescription | not total fatigue, not injury risk |
| `trunk_stability` | yes | demand to resist unwanted trunk/pelvis motion and maintain position under load | not balance skill alone, not joint stability |
| `technical` | yes | motor-skill complexity and precision needed for a safe, effective repetition | not physiological fatigue |
| `local_muscular` | yes | capacity to impose challenging local work on the prime movers at typical prescriptions | not muscle size or activation percentage |
| `systemic` | allowed, `unknown` by default | whole-body cardiovascular/metabolic demand, only where actually measured | not inferred from "compound" |
| `eccentric_damage` | allowed, `unknown` by default | evidence of elevated eccentric loading with damage/recovery markers | not assumed from eccentric emphasis |

### 1.1 Level definitions per dimension

`unknown` is always allowed and is the default. **`unknown` is not `low`.** The same word does
not mean the same thing across dimensions:

| level | axial_spinal | trunk_stability | technical | local_muscular |
|---|---|---|---|---|
| **high** | the spine/trunk is a limiting structure at working loads (barbell squat, deadlift, RDL, good morning, heavy back extension) | standing or unilateral free-weight work where position must be actively controlled under load | multi-joint free-weight lift with positions that fail silently and need coaching (squat, deadlift, Olympic-adjacent, heavy row) | large-range, multi-joint work on the prime movers at the prescribed effort |
| **moderate** | meaningful trunk loading but not the limiting structure (front squat, split squat, supported row, hip thrust) | some postural demand, partly supported (trap-bar deadlift, standing press) | a stable variant with a real positional requirement (trap-bar deadlift, leg press with setup) | isolated or supported work with a real strength stimulus |
| **low** | supported, seated, supine or fixed-path work that does not load the spine meaningfully (leg curl, leg extension, chest-supported row, pushdown) | machine or bench-supported work (leg press, belt squat, seated press) | fixed-path machine with little positional risk (leg extension, leg curl, pushdown) | small-muscle or short-range isolation |
| **unknown** | no defensible claim | no defensible claim | no defensible claim | no defensible claim |

Local muscular demand is a property of the *typical prescription*, so it is the weakest of the
four: record it only where the exercise's role in this programme makes it meaningful.

### 1.2 Ranges and the upper-bound rule

The seed table in the specification uses ranges ("moderate–high"). Storing a range makes a
strict "lower on the targeted dimension" comparison ambiguous, so:

- record **one level**, the **upper** end of the plausible range (conservative: assume more
  demand), and put the range in `rationale`;
- if two dimensions' evidence conflicts so that no upper bound is defensible, set `unknown`.

A substitution may only use a dimension when **both** exercises have a level other than
`unknown` for it (hard rule, tested in Phase 4).

## 2. File schema (proposed)

```yaml
schema_version: "1.0.0"
reviewed_on: "2026-10-28"
# One entry per claim, cited by id from the exercise entries.
evidence:
  EV-SQUAT-AXIAL-01:
    citation: "Author. Title. Journal, year."
    doi: "10.xxxx/xxxxx"          # or url; one is required
    study_type: systematic_review # systematic_review | controlled | biomechanical | expert
    population: "trained lifters" # as reported, not invented
    outcome: "spinal compression at 80% 1RM"
    applicability: "barbell back squat; not a belt squat transfer"
    confidence: supported         # supported | provisional | contested
exercises:
  ssb_squat:
    axial_spinal:   {level: high, confidence: supported, reason: "...", evidence: [EV-SQUAT-AXIAL-01]}
    trunk_stability:{level: moderate, confidence: provisional, reason: "safety-bar squat; ..."}
    technical:      {level: high, confidence: provisional, reason: "..."}
    local_muscular: {level: high, confidence: provisional, reason: "..."}
    systemic:       {level: unknown}
    eccentric_damage:{level: unknown}
```

Every non-unknown entry carries a single `level`, a `reason`, and — when the claim is
`supported` — at least one `evidence` id. There is no range field and no aggregate.

### 2.1 Validation rules

1. Every key under `exercises` must be a canonical taxonomy id; unknown ids are refused.
2. `level` ∈ {`unknown`, `low`, `moderate`, `high`}; `unknown` may omit `reason`/`evidence`.
3. A non-unknown level must have a `reason` and a `confidence` (default `provisional`);
   `supported` and `contested` must cite at least one existing `evidence` id.
4. An evidence entry must have `citation`, one of `doi`/`url`, `study_type`, `confidence`,
   and `reviewed_on` on the file.
5. No aggregate, no weights, no 1–10 rescaling: a test refuses a top-level "score" key.
6. A rendered coverage report states, per dimension: covered ids, `unknown` rate, and the
   provisional/supported split.

### 2.2 Relationship to existing properties

- `axial_spinal` is **not** `spinal_cost`. `spinal_cost` is the ordinal cost of one
  high-fatigue exposure under `PRG-SPINE-001`; `axial_spinal` is a descriptive demand class.
  Where both exist they must not contradict (`high_fatigue_spinal: false` + `axial_spinal: high`
  is allowed — a supported row still loads the trunk less than a squat — but a test should flag
  the obviously inconsistent direction).
- `local_muscular` is **not** `primary_muscles`; the muscle list stays in the taxonomy and is
  used for stimulus preservation in Phase 4.
- Nothing here changes load, RIR, sets or progression.

## 2.3 How to add or change a rating

The shipped file is reviewed evidence. The athlete's own ratings go to a **git-ignored local
overlay**, `config/exercises/demands.local.yaml`, which is merged over it per exercise and
dimension:

```bash
# what is still missing (four in-scope dimensions, reachable ids only)
strength-coach exercise demands unrated

# rate one dimension; confidence defaults to provisional
strength-coach exercise demands set --exercise seal_row --dimension axial_spinal \
  --level low --reason "chest-supported frame, no trunk load"

# remove a local override (the shipped claim, if any, applies again)
strength-coach exercise demands clear --exercise seal_row --dimension axial_spinal

# force a dimension to unknown even when the shipped file rates it
strength-coach exercise demands set --exercise ssb_squat --dimension technical \
  --level unknown
```

Rules the command enforces, because a rating is a claim rather than a preference:

- `supported` needs at least one evidence id that already exists in the shipped file; the
  overlay cannot invent evidence.
- A non-unknown level needs a `--reason`; the overlay never adds a source it does not have.
- A rejected write leaves the previous overlay byte-for-byte intact.
- The digest covers the shipped file **and** the overlay, so a prescription can cite exactly
  which catalogue it used.

The same write path is available in the app: **Exercises → Details → Demand profile → Rate this
dimension** (or **Clear local rating**) posts to `/api/exercises/demands`, which calls the same
`set_claim`/`clear_claim`. The form's **Evidence** checklist is the same list as the
`evidence:` block below and is empty when that list is empty; it is *required* when the
chosen confidence is `supported`, so the browser cannot record a citation the reviewed file
does not define. (A checkbox list, not a multi-select: iOS Safari shows a multiple select as
"0 items" regardless of the selection.) The table updates immediately and the reviewed file is never touched from the
browser. Editing the YAML directly is supported and reviewed like any config change. The
overlay is for quick, honest "I know this lift" corrections; anything with a citation belongs
in the shipped file.

## 3. Scope and coverage

- **Coverage target:** the 65 canonical ids reachable from the shipped templates and their
  configured candidates. Ids outside that set stay absent (treated as `unknown`), which is the
  honest answer for an unrated exercise.
- **Deep research:** about 25 ids, chosen as the exercises the athlete actually trains plus the
  plausible substitution candidates for those slots.
- **Never populate** synthetic/`pattern:*` ids.

## 4. What these values may and may not be used for

Allowed: display in the Exercises catalogue; a deterministic "targeted dimension is strictly
lower and both are rated" check for a suggested substitution; explaining why a suggestion was
declined.

Not allowed: ranking all exercises, aggregating dimensions, converting to a fatigue score,
sending values to the LLM as if they were measured, or treating `low` as safe. A demand
profile is evidence about a movement, not a prediction about a person on a given day.

## 5. Populated evidence and coverage (2026-10-28, updated 2026-11-22)

This section is the human-readable **inventory of evidence ids**: the table below lists every
id, what it supports and its limits. The machine-readable source is the `evidence:` block in
`config/exercises/demands.v1.yaml` (the UI dropdown and `--evidence` read from it), and the
full bibliography with DOIs is [REFERENCES.md](../reference/REFERENCES.md). A new id can only be added by
editing the reviewed file with a real citation; the local overlay cannot invent one.

Four claims meet the `supported` bar: the two from the 2026-10-28 pass, the Bulgarian split
squat's local-muscular claim added 2026-11-22, and the loaded carry's trunk-stability claim
added 2026-12-25. The rest are `provisional` expert classification, which is what the
specification asked for as a seed.

| evidence id | supports | study type | limits |
|---|---|---|---|
| `EV-CHOLEWICKI-1991` | sumo deadlift axial demand is `high` (measured L4/L5 load; sumo reduced but did not remove it) | controlled, heavy deadlifts | barbell variants only; no trap-bar transfer |
| `EV-YANAGISAWA-2020` | deadlift loads the lumbar discs (corroborates axial `high`) | controlled, MRI | deadlift only |
| `EV-JOSEPH-2020` | belt squat is a real squat variant with comparable lower-body activity | controlled, EMG | activity is not spinal load; the `low` axial rating is inference |
| `EV-NORDIC-DAMAGE-2025` | Nordic curl `eccentric_damage` is `high` (strength and ROM fell 3-4 days, soreness days 2-3) | controlled, 13 trained men | one session, small sample; damage ≠ injury risk |
| `EV-ARAKAWA-2023` | Bulgarian split squat `local_muscular` is `high` (hip extension moment 44-47 % greater than a back squat at matched relative load) | controlled, 8 rugby players, 10RM | joint-moment comparison against the back squat, not an EMG or hypertrophy claim |
| `EV-MAUSEHUND-2019` | Bulgarian split squat `local_muscular` is `high` (biceps femoris higher than the split squat at equal effort, glute max and vastus lateralis equal) | controlled, EMG, 11 trained subjects | activation at matched relative effort; not a load or fatigue claim |
| `EV-ELLESTAD-2024` | loaded carries (farmer's and suitcase) `trunk_stability` is `high` (high bilateral trunk EMG) | biomechanical, EMG | loaded carries only; activity is not a fatigue or injury-risk measure |

<!-- BEGIN GENERATED DEMAND COVERAGE -->
<!-- generated by tools/build_catalogue.py --write; do not hand-edit -->

Reachable ids: **145** · rated on at least one dimension: **115** (79.3 %) · reviewed 2026-10-28 · digest 95bde842a755564b

| dimension | rated | unknown | unknown rate | supported | provisional |
|---|---:|---:|---:|---:|---:|
| axial_spinal | 115 | 30 | 20.7 % | 6 | 109 |
| trunk_stability | 115 | 30 | 20.7 % | 1 | 114 |
| technical | 115 | 30 | 20.7 % | 0 | 115 |
| local_muscular | 115 | 30 | 20.7 % | 6 | 109 |
| systemic | 6 | 139 | 95.9 % | 0 | 6 |
| eccentric_damage | 1 | 144 | 99.3 % | 1 | 0 |

<!-- END GENERATED DEMAND COVERAGE -->

Rated ids: **65 of the 67 reachable ids**, including the profiles promoted from the local
overlay on 2026-12-18.

`rdl`, `carry` and `conventional_deadlift` are rated as well, although they are outside the
67-id coverage denominator: `rdl` is prescribable only through the compensation slot,
`conventional_deadlift` only through the resolver hinge pool, and `carry` is a taxonomy pattern
no pool selects. All three are recorded in `config/catalogue-exceptions.yaml`.

Still unrated: `hip_thrust` and `single_leg_db_rdl` have no demand profile, so they abstain from
demand-based comparisons until someone records one.

**Note on the specification's leg-press example:** there is no `leg_press` entity in the
taxonomy, so it cannot be a configured candidate. Belt squat and hack squat are the available
lower-axial squat alternatives; adding a leg press would be a taxonomy change first.
## 6. Open evidence questions

1. Which of the four in-scope dimensions has enough exercise-specific evidence to be
   `supported` rather than `provisional`? (Expect: axial only, and even then partly
   inference.)
2. Trap-bar high vs low handles: does the catalogue distinguish them, and is there
   implement-specific evidence? If not, both stay `provisional`.
3. Belt squat and leg press: axial `low` is defensible; `systemic` stays `unknown`.
4. Nordic curl: eccentric damage evidence is direct (injury literature), but is it damage or
   adaptation? Keep `eccentric_damage` provisional and `local_muscular` high.
5. Any exercise where the specification's seed value cannot be defended: retain `unknown`.

## Related

- **Used by:** [FATIGUE-SIGNALS.md](FATIGUE-SIGNALS.md) (Part C)
- **Decisions:** [DECISIONS.md](../decisions/DECISIONS.md) (`DEC-DEMAND-01`)
- **Identity source:** [DATA-MODEL.md](../architecture/DATA-MODEL.md), [EXERCISE-VARIANTS.md](EXERCISE-VARIANTS.md)
- **Evidence:** [REFERENCES.md](../reference/REFERENCES.md)
- **Open questions:** [OPEN-QUESTIONS.md](../reference/OPEN-QUESTIONS.md)
- **UI surface:** [UI-MAP.md](../reference/UI-MAP.md)
- **Roadmap:** [ROADMAP.md](../../../ROADMAP.md) §4.19

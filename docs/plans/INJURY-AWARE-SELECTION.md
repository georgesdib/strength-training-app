# INJURY-AWARE LIFT PREFERENCE — plan

**Status:** **implemented 2026-12-12** (`DEC-RESOLVER-40`; the [implementation record](#8-implementation-record-2026-12-12)
lists the files and verification). The owner asked for generated prescriptions to rank lifts by
back-friendliness and, more generally, injury-friendliness. Scope decisions: **all regions**,
**automatic in generated prescriptions**, and **the safety preference overrides a required top
set**.

**Canonical location:** this file, backend repository. The change is server-side selection policy;
it has no client, schema, API-shape or migration requirement.

## 1. Why

Today the resolver treats an active injury as a hard filter only:

- a level-1 flare excludes the region's **direct** links; a level 2–3 flare excludes every linked
  lift ([`injury_signal.py`](../technical/readiness/INJURY-SIGNAL.md));
- among the remaining (mostly indirect) candidates there is **no ranking** — the joint beam scores
  volume, time, spinal-cap headroom, validation issues and top-set status, but not which lift spares
  the sore region.

The legacy fixed-path selector does carry a flat 0.15 `injury_penalty` for linked lifts
(`config/selection.v1.yaml`), but that path is not what builds resolver plans. The owner wants that
idea extended into the production resolver, automatically, for every region.

The policy constraint is fixed by `Q22`: injury is a **constraint, ceiling or penalty and must never
boost a candidate**. This plan therefore penalises regional loading; it does not reward a lift for
being "safe".

## 2. What counts as friendliness

A lift is friendlier to an active region when the session loads that region less. Two existing,
public sources are enough:

1. **The injury link map** (`config/injuries.v1.yaml`) — direct links are already excluded at level 1;
   indirect links survive and are the ones the ranking can grade.
2. **The demand profile** (`config/exercises/demands.v1.yaml`) — `axial_spinal`,
   `trunk_stability` and `local_muscular` are ordinal levels with confidence and reasons.

The ranking is **session-level**, not a per-candidate pre-sort: the beam already builds complete
prescriptions, so it can weigh the actual number of sets of each lift. This also avoids counting the
same lift twice.

## 3. Design

### 3.1 Scope — active regions only

The preference applies only when a region status is `active` (latest reading above 0). It does not
apply to `monitoring`, `review`, unknown or 0. Consequences:

- level 1: direct links are already excluded; the penalty grades the remaining indirect candidates;
- level 2–3: every linked lift is already excluded, so the penalty changes nothing there;
- no reading: no change (missing input is unknown, not safe or unsafe).

### 3.2 Regional load

For each active region and each assigned working item:

```text
risk(item, region) = link_weight × demand_score(item, region)
link_weight        = 1 for an indirect link (direct links are already excluded)
demand_score       = Σ region_weights[dimension] × level_value(demand)
level_value        = high 1.0, moderate 0.5, low 0.0, unknown 0.5 (neutral assumption)
regional_load      = Σ(sets × risk) / Σ(sets)        # normalised 0–1 per region
```

`region_weights` is a new, reviewed table in `config/injury-preference.v1.yaml` (the loader
refuses a region present in the injury config but missing here). A starter mapping:

| Region | axial_spinal | trunk_stability | local_muscular |
|---|---|---|---|
| low_back | 1.0 | 0.5 | — |
| upper_back | 0.5 | 1.0 | — |
| core | — | 1.0 | — |
| shoulder | — | — | 1.0 |
| biceps | — | — | 1.0 |
| forearm | — | — | 1.0 |
| knee | — | — | 1.0 |
| hip_groin | — | — | 1.0 |
| quadriceps | — | — | 1.0 |
| hamstring | — | — | 1.0 |
| lower_leg | — | — | 1.0 |

These weights are an **assumption** (`ASSUMPTION-60`), not evidence. The table lives beside the
region links so one review can change both together. Demands that are `unknown` score neutral, so
an unrated lift is not silently treated as the safest choice.

### 3.3 Penalty in the beam

The load is a component in `score_components` **and** a lexicographic dimension in
`AssignmentEvaluation.quality_key` after volume/time and before warnings, so it decides between
otherwise equal finalists instead of only breaking a tie on the additive score.

```text
penalty = INJURY_LOAD_WEIGHT × max(regional_load over active regions)
```

- lower is better, like the other penalties;
- the maximum (not the sum) prevents one lift with two active regions being punished twice;
- a cap keeps the term below structural/feasibility penalties;
- the default weight is calibrated in WP3 so a level-1 back flare flips a representative squat
  session from a high-axial main lift to a low-axial one when everything else is equal, without
  overriding volume, time or structural failures;
- every reason is visible: “spared low-back loading (regional load 0.14)”.

Because the beam explores by candidate rank, the candidate pools are also **pre-ordered by the
same risk** (stable, lower first) when an active region is present. Without that, a safer lift can
be pruned by the beam width before it is ever evaluated; the evaluator ranking then chooses among
the sessions that were actually built.

### 3.4 Required top set yields to safety

The owner accepted that safety outranks a **required** top set. When the penalty-selected main lift
is not top-set eligible:

- the plan uses the safer lift and reports the top-set outcome as `fallback` with reason code
  `safety_override` (not `unsatisfied`);
- `preferred` behaves the same way;
- deload, competition taper and missing-load blocks keep their existing design statuses.

This is additive on the wire (`reason_code` is a string), so no client change is needed.

### 3.5 No main lift at all — accessory-only fallback

When no main lift is eligible (for example, a mild back flare removes every hinge on a hinge
day), the resolver reports `no_main_lift`. The engine then issues the existing **accessory**
session identity with the effective minimum-session target (requested minimum target, else the
smallest configured minimum target, capped by the profile maximum; 30 minutes at the current
config) instead of failing the request. The plan carries an `injury_modified` note naming the
requested session, the blocked pattern, the active regions and `fallback: accessory_only`, plus
a warning. Web auto scheduling, the iOS worker and the CLI do the same when the scheduler has no
session type at all. With the flagged Rust prescriber the rescue happens inside the requested
template and keeps the requested `session_type` (see `rust/README.md` and
[`RUST-RESOLVER-AS-IMPLEMENTED.md`](../technical/methodology/RUST-RESOLVER-AS-IMPLEMENTED.md) §6.2).
No main lift is restored or substituted; other resolver errors still raise.

### 3.6 Switch

A settings-profile key `resolver.injury_preference.enabled` (default **on**) lets the owner turn the
ranking off without a code change. The weight stays an internal assumption first; exposing it as a
tunable is a follow-up if calibration shows a need.

## 4. Work packages

| WP | Work | Files |
|---|---|---|
| WP0 | Decision record and the region→demand weight table; the settings key | `docs/technical/decisions/DECISIONS.md`, `config/injury-preference.v1.yaml`, `settings_registry.py` |
| WP1 | Risk function with unit tests: link weight, demand levels, unknown neutral, normalisation, max across regions | new `strength_coach/features/injury_preference.py`, `tests/test_injury_preference.py` |
| WP2 | Beam integration, reasons and diagnostics | `prescribe/evaluator.py`, `tests/test_injury_preference.py`, `tests/test_resolver_wiring.py` |
| WP3 | Calibration fixtures and the weight; the level-1 back squat scenario | `tests/test_resolver_wiring.py` or a focused resolver test |
| WP4 | Top-set `safety_override` propagation and tests | `prescribe/top_set.py`, `prescribe/resolver.py`, `tests/test_top_set*.py` |
| WP5 | Documentation: resolver algorithm, injury signal, API note, limitations row; shadow replay report | `docs/technical/methodology/RESOLVER-ALGORITHM.md`, `docs/technical/readiness/INJURY-SIGNAL.md`, `LIMITATIONS-REGISTER.md`, `API.md` |

No migration, no schema change, no iOS change.

## 5. Tests and acceptance

1. No active region → byte-identical plans to today (all resolver fixtures unchanged).
2. Level-1 low back on a squat day → the low-axial squat candidate wins when all else is equal.
3. Level-1 back with a required top set and a top-set-ineligible safer lift → `fallback` +
   `safety_override`, no `unsatisfied`.
4. Level-2/3 low back → unchanged hard-exclusion behaviour.
5. Every region has a mapping and at least one fixture; an unmapped region fails the test rather
   than silently doing nothing.
6. Unknown demand → neutral, never the safest or riskiest by accident.
7. Two active regions → max, not sum; cap respected.
8. Determinism, digest inputs unchanged, `./check.sh full` green.
9. Shadow replay over the last 12 weeks: count how often the main lift and accessories would change,
   and report the trade-offs (volume, spinal headroom, top-set status). No outcome claim.

## 6. Risks and limits

| Risk | Mitigation |
|---|---|
| The ranking quietly becomes injury targeting | It is a penalty on current-region load only; no lift is boosted and no weakness rule reads it |
| Demand levels are provisional and partly inference | Weights are assumptions; unknown is neutral; a limitation row records the evidence gap |
| A permanent bias toward machines erodes specificity | Active flares only, level-1 only in practice; the setting can be switched off; shadow report shows how often a main lift changes |
| Required top set is silently dropped | The outcome is explicit `fallback` + `safety_override`, tested |
| Link map is mechanical, not causal | Documented already (`ASSUMPTION-10`); the ranking claims nothing about cause |

## 7. Rollout

1. Land WP0–WP5 on `development`; run the targeted suites and `./check.sh full`.
2. Restart `strength-coach-web`; verify a read-only resolver preview on a date with an active
   region.
3. Keep the switch on; if the owner dislikes the choices, turn it off and reopen the plan.
4. Rollback is the switch or a revert of the evaluator term; no stored data changes.

Effort: roughly 2–3 server days including tests and the shadow run.

## 8. Implementation record (2026-12-12)

| File | Change |
|---|---|
| `config/injury-preference.v1.yaml` | New reviewed region→demand weights; all 11 regions mapped; unknown = 0.5 |
| `strength_coach/features/injury_preference.py` | New loader, validator and session-level regional-load function; loads the demand catalogue, scores only `active` regions and reports the maximum |
| `strength_coach/prescribe/evaluator.py` | Load component, score penalty and lexicographic placement; `safety_override` rewrite for an unsatisfied `outside_policy` top set |
| `strength_coach/prescribe/generator.py` | Stable candidate pre-order by regional risk while a region is active, so the safer lift reaches the beam |
| `strength_coach/prescribe/resolver.py` | Passes the setting into every beam evaluation; compares omitted required patterns on their volume-ledger key, so `core_anti_extension`/`squat_unilateral` are recognised and the injury-modified session builds instead of failing; flags `no_main_lift` |
| `strength_coach/prescribe/engine.py` | `_accessory_fallback`: 30-minute accessory-only plan with the blocked pattern, active regions and `fallback: accessory_only` |
| `strength_coach/web/server.py`, `web/ios_plan_worker.py`, `cli.py` | Catch `NoSessionAvailable` for auto scheduling and use the same accessory fallback |
| `strength_coach/settings_registry.py`, `prescribe/resolver_settings.py` | `resolver.injury_preference.enabled`, default on |
| `tests/test_injury_preference.py` | Regional load, unknown demand, max across regions, config validation, override and score |
| `tests/test_resolver_wiring.py` | Level-1 back flare prefers the low-axial squat support; required top set becomes `fallback`/`safety_override` |
| `tools/injury_preference_shadow.py` | Read-only 12-week shadow replay: copy the database, build each active date twice (setting off/on), compare main lift, injury load, volume/time and top-set status; tries every session type and reports a date with no buildable full session as unavailable, not as an error |
| `docs/technical/methodology/RESOLVER-ALGORITHM.md`, `docs/technical/readiness/INJURY-SIGNAL.md`, `docs/technical/reference/LIMITATIONS-REGISTER.md`, `docs/technical/reference/SANITY-CHECKS.md` | Behaviour, safety boundary, `LIM-80` and `ASSUMPTION-60` |
| Portfolio `docs/contracts/IOS-R7-CONTRACT.md` | `safety_override` added to the frozen top-set reason codes |

Verification: `./check.sh full` passes (2707 tests), as do `ruff`, the targeted suites
(`test_injury_preference`, `test_resolver_wiring`, `test_evaluator`, `test_settings_registry`,
`test_resolver_settings`), the documentation tests and the portfolio suite.

**12-week shadow replay** (`tools/injury_preference_shadow.py`, 2026-12-12): 12 active dates,
**12 evaluated**, no errors and no unavailable dates. The main lift changed on **5 of 12** dates —
SSB squat → hack squat on 2026-12-07 through 2026-12-11, the low-back flare run — with no accessory
change and no volume/time difference. The 2026-12-07 low-back load fell from 0.3077 to 0.2308; on
the later dates the maximum was another active region (shoulder), so the max stayed flat while the
main lift still moved. The first replay returned zero changes because the beam never evaluated a
safer candidate; the core-active dates then failed until the omitted-pattern check compared
volume-ledger keys instead of raw patterns (`core_anti_extension` → `core`). This is an ordinal
policy check, not outcome evidence.

The `strength-coach-web` service was restarted on 2026-12-12 and serves the new Resolver key
(30 Resolver settings in `/api/settings`).

Boundary check (2026-12-07, live copy): requesting the hinge session returned `session_type:
accessory` with `fallback: accessory_only`, the blocked `hinge` pattern, the three active regions
and a 30-minute target; the plan contained the safe row, hip-extension and split-squat work and no
main lift.

## Related

- [Resolver algorithm](../technical/methodology/RESOLVER-ALGORITHM.md)
- [Injury signal](../technical/readiness/INJURY-SIGNAL.md)
- [Injury configuration guide](../guides/INJURY-CONFIG.md)
- [Limitations register](../technical/reference/LIMITATIONS-REGISTER.md)
- [Open questions](../technical/reference/OPEN-QUESTIONS.md) — Q22

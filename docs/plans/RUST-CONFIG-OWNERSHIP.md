# Rust core owns configuration and slot decisions — plan

Issue [#172](https://github.com/georgesdib/strength-training-app/issues/172). Checked against
`development` at `e9e5597` (resolver input schema v35). The owner approved the design. Code names
are stable; line numbers move, so search for the name.

## 1. How to use this plan

One PR per session, in order. Each PR section says what to do, what to leave alone and when it is
done.

**Starter prompt** for a new session:

> Read `AGENTS.md` and `docs/plans/RUST-CONFIG-OWNERSHIP.md` in `strength-training-app`. Do PR
> **(id)** only. Follow sections 1 to 4. Open a PR into `development`, do not merge it, then
> report and stop.

Rules for every PR:

1. Start from the latest `development`. Check that the PRs it depends on are merged.
2. Do only the listed work. If something else looks wrong, write it in the PR description.
3. Do not change a training value, threshold or rule. Section 2 lists the only agreed changes.
4. Update the status table below in the same PR.
5. Use synthetic data only. Never commit or send anything from `data/` or `private/`.

**Stop and ask the owner** when:

- a comparison test differs and the cause is not an obvious mistake in your change;
- a shipped or local config file fails a new check;
- a step needs a new threshold, default or training rule, or a database migration;
- the plan does not match the code in a way that changes the design.

Never make a comparison pass by loosening it, and never skip a test.

### Status

"Stronger" means use a stronger model, or have one review the PR before it merges.

| PR | Work | Depends on | Model | Status |
|---|---|---|---|---|
| 1A | Save baselines; stop disk reads during a build | – | Cheaper | done |
| 1B | Setting definitions become a config document | 1A | Cheaper | done |
| 1C | Move the last policy values into config | 1B | Cheaper | done |
| 2A | Core resolves settings | 1C | Stronger | done |
| 2B | Core resolves feature policies and the volume budget | 2A | Stronger | done |
| 2C | Python uses the core for settings and policies | 2B | Stronger | done |
| 3A | Core resolves exercises and templates | 2C | Stronger | open |
| 3B | Python uses the core for exercises and templates | 3A | Cheaper | open |
| 4A | Switch the remaining readers in `features/` and `domain/` | 3B | Cheaper | open |
| 4B | Switch `prescribe/`, web and CLI; delete old parsers; add the guard | 4A | Cheaper | open |
| 5A | Session build takes raw config | 4B | Stronger | open |
| 5B | The other core modes take raw config; delete projections | 5A | Cheaper | open |
| 6 | Accessory-only sessions use full collections (**changes workouts**) | 5B | Stronger | open |
| 7 | Swaps and additions become a short request | 5B | Cheaper | open |
| 8 | Core states the remaining results | 7 | Cheaper | open |
| 9 | Close-out documentation | all | Cheaper | open |

## 2. Decisions already made

1. **The core prepares the configuration.** It receives raw config documents and saved settings
   changes and resolves them. Python calls the core and keeps no second version.
2. **Accessory-only sessions choose from full collections.** Today's narrowing is not reproduced.
   A collection gives at most one slot. There is no separate limit of one slot per pattern.
3. **No backward compatibility and no Python/Rust parity.** Drop the old input schema at each
   bump. The flag-off resolver may give different plans. Saved database rows must stay readable.
4. **The phone shows no advisory notes offline** in its first version.
5. **The RIR 2-3 calibration target moves to the velocity settings** at the same value.
   `PRG-RIR-001` does not change.

The flag-off Python resolver and the forecast stay (#156).

## 3. Target design

```
raw config documents + saved settings changes --+
athlete rows and host state --------------------+-->  core  -->  plan
request (date, type, options) ------------------+

raw config documents + saved settings changes ---->  core --config-only  -->  resolved config or errors
```

One Rust function, `config::resolve`, serves both routes.

| Concern | Owner |
|---|---|
| Reading files, YAML syntax, YAML to JSON | Host: Python on the server; the phone receives JSON |
| Local overlays, defaults, settings changes, validation, cross-checks | Core |
| Which saved settings row applies on a date | Core; the host sends the dated rows |
| Saving settings, confirmation prompts, replacing plans after a change | Host |
| Reviews, monitoring, observations, intelligence config | Python, unchanged |

**Core-owned documents:** every document in `ConfigBundle` (`prescribe/inputs.py`), plus
`settings_defaults`, `taxonomy`, `exercise_demands`, the new `settings_registry`, and the local
overlays of any of these. Every other key in `utils/config_io.py` stays with Python.

**YAML stays in Python.** The core gets no YAML library. Numeric week keys in
`undulation.v1.yaml` become strings in JSON. Template, resolver-policy and rule documents carry a
SHA-256 of their exact text for provenance; the host computes it and sends it with the document.

### Consequences to respect

- **Python needs a working core for settings.** If the binary is missing or broken, settings,
  charts, forecast and the flag-off resolver show a clear error. They never fall back to a second
  copy of the rules.
- **The core cannot find itself.** `rust_resolver.cli_path` and `rust_resolver.timeout_seconds`
  become host settings, read by a small Python bootstrap. A profile can override them today, so
  the bootstrap reads the saved row too. The core resolves every other setting.
- **No core call at import time.** `settings_registry.py` loads `VolumeConfig` and builds
  `SETTINGS` when imported. That must become lazy before Python calls the core for config.
- **Cache the resolved config** in memory, keyed by the document stamps and the settings rows. One
  request makes at most one config call.

### Speed limits on the server

The server is an ODROID-C4. Timings from a laptop or cloud machine do not count. The owner runs
`tools/config_timing.py` there; give them the exact command and the commit.

| What | Limit | Checked in |
|---|---|---|
| `--config-only`, cold | 100 ms (proposed) | 2C, 3B |
| Settings page and charts, warm | No slower than before the PR | 2C, 4B |
| Full prescription | No slower than the table below | 5A, 5B, 6 |
| Accessory-only search | Within the node budget and `timeout_seconds` | 6 |

Medians on the ODROID with the real database at `d0f1342`:

| Measurement | Time | Of which core |
|---|---:|---:|
| Squat | 6.3 s | 1.0 s |
| Hinge | 6.8 s | 1.5 s |
| Bench + squat | 4.8 s | 0.6 s |
| Bench + hinge | 4.8 s | 0.5 s |
| Accessory | 4.6 s | 0.5 s |
| Config, first read | 182 ms | – |
| Settings, first resolve / repeat | 78 / 33 ms | – |
| Core start, empty / 212 KB input | 4 / 22 ms | all |

If the cold call misses its limit, ask the owner before keeping a core process running.

## 4. Checks for every PR

```bash
./check.sh                # while editing and before each push
./check.sh rust           # when Rust changed
REQUIRE_RUST_CLI=1 .venv/bin/python -m pytest tests/test_rust_ownership_guard.py \
  tests/test_rust_prescriber.py tests/test_rust_corpus.py -q
```

Also run the tests that cover what you changed. Do not run the full suite (`./check.sh full`);
say in the PR that you did not. When the change touches phone plans or their saved format, add:

```bash
REQUIRE_RUST_CLI=1 .venv/bin/python -m pytest tests/test_ios_workflow.py -n 0 -q   # ./check.sh leaves this out
```

Build the core first with
`cargo build --manifest-path rust/Cargo.toml --release --locked -p resolver-cli`. A stale binary
gives confusing failures.

**A schema bump touches all of these:** `SUPPORTED_SCHEMA_VERSION` in
`rust/resolver-core/src/input.rs`; `SCHEMA_VERSION` in `prescribe/rust_export.py`; the three files
in `rust/schema/`; the fixtures in `rust/fixtures/`; the offline checker
`prescribe/rust_validity.py`; `RUST-INPUT-OWNERSHIP.md`; `rust/README.md`. The numbers below
assume nobody else bumps it first; take the next free one.

From 2C on, deploying needs a rebuilt `resolver-cli` and a service restart. Say so in the PR. Only
the owner deploys.

## 5. The PRs

### PR 1A. Baselines, and no disk reads during a build

**Do**

- Add `tests/test_config_ownership_baseline.py`. It uses `build_synthetic_store` from
  `tests/test_rust_corpus.py` with fixed seeds and covers: the five session types, a deload, a back
  flare, a top set, a swap and an addition. Save the plans as JSON under `tests/fixtures/`,
  without run ids, timestamps and `input_hash`. Keep the exported input out of the fixture,
  because its shape changes later.
- Provide one documented command that regenerates the fixture. Later PRs use it only where this
  plan says workouts change.
- `generator._spinal_rule()` reads the rules file. Give it the gathered rule text instead.
- `rust_export.build_plan_review_facts()` uses the taxonomy singleton and
  `MinimumSessionConfig.load()`. Pass it the gathered config.

**Done when** the fixture passes twice in a row, and a test shows that
neither function reads a config file when it is given the gathered config.

### PR 1B. Setting definitions become a document

**Do**

- Add `config/settings-registry.v1.yaml`. Each of the 185 entries of `SETTINGS` gets: key, group,
  label, kind, source document, the path of its default there, class, description, bounds, choices.
- Register it in `config_io` and build `SETTINGS` from it. Delete `_definitions()`.
- Entries generated from other config, such as volume landmarks per group and attribution scope
  per injury region, become templates in the document that expand over those groups and regions.
  Do not copy the group or region lists.
- Keep the public names `SETTINGS`, `BY_KEY`, `default_for` and `snapshot`.

**Done when** a test shows that the loaded definitions equal the old ones field by field. Write it
before deleting the old code, and keep the expected values as a fixture.

### PR 1C. The last policy values move into config

| Value | Today | New home |
|---|---|---|
| RIR 2-3 calibration target | `DEFAULT_RIR_TARGET`, `domain/rir.py` | Settings `vbt.target_rir_low` and `vbt.target_rir_high` |
| Blank suitability answers | `SUITABILITY_DEFAULTS`, `domain/athlete_state.py` | A `suitability_defaults` block in `settings-defaults.v1.yaml`; not an athlete setting |

**Do**

- Keep the values exactly as they are. Give each a comment with the domain reason.
- Update every user of `rir.target_for`: `features/derived.py`, `features/vbt_calibration.py`,
  `prescribe/rust_export.py`. Also the default RIR fields in `web/server.py`. Keep the
  empty per-exercise override and the allowed-window check.
- Settings go from 185 to 187. Update the 1B fixture for the two new keys only.

**Done when** the baseline is unchanged and no policy value is left in those two modules.

### PR 2A. Core resolves settings

**Do**

- Add `rust/resolver-core/src/config/` and a `--config-only` mode with its own schema version. The
  input is the documents, the dated settings rows and the date.
- Port from `settings_registry.py` and `settings_profile.py`: defaults from each document, choice
  of the row for the date, merging, type and bound checks, and the checks in
  `_validate_overrides`.
- Port `_normalise_overrides`. Saved rows are append-only, so old forms (`windows_hours`, top-set
  `ask` and `on`) must still resolve.
- Return **all** errors, each with document, key and message, not only the first.
- Python does not use the mode yet.

**Done when** Rust and Python agree on the shipped defaults, on every setting changed one at a
time to each bound or choice, on each old form, and on a list of invalid values.

### PR 2B. Core resolves feature policies and the volume budget

**Do**

- Port what `features_from_documents` builds. Include the `volume.local.yaml` merge now in
  `gather._volume_document`.
- From `BudgetConfig.from_document` and its profile overlays, port only the budget fields the
  core or other Rust-mode code uses: weekly targets (with the managed, ledger and pattern keys
  they are counted under), set accounting, indirect credit, tolerance, band minimum, set seconds
  and warm-up estimate. The core never applies the volume-budget stage.
- Do not port `enabled`, trim, top-up ceilings, compensation, drop, session caps or the accessory
  minimum. They stay in Python, read by `BudgetConfig` for the flag-off resolver, and go with it
  (#156). Rust mode still reads two of them through that reader: the weekly panel's `feasibility`
  (session caps) and the "drop is not applied" note (`enabled`, drop). When #156 retires the
  flag-off resolver (owner's decision): keep the panel's "target may be unreachable" warning, so the
  session caps stay and must then come from the core; remove the "drop is not applied" note with the
  drop settings.
- Use one injury policy. Today `FeatureSettings.injury_config` leaves two structural overrides out
  when the Rust flag is off. That exception goes, as decision 3 allows.
- Make these required, with an error naming the key: the ported budget fields that
  `volume_budget.py` fills with defaults in code. Shipped config already states them.

**Done when** the output equals `FeatureSettings`, and the ported budget fields of
`BudgetConfig`, field by field, for the same cases as 2A. The fields left in Python are not
compared.

### PR 2C. Python uses the core for settings and policies

**Do**

- Add one Python client module for `--config-only`: bootstrap of path and timeout, cache, and one
  error type. Reuse `rust_prescriber._run_rust_process`.
- Keep `resolved_registry`, `state`, `save`, `budget_overrides` and `feature_settings` as the
  public functions, so callers in web, CLI, `workout.py`, `modalities.py` and
  `features/cardio_metrics.py` do not change. `features_from_policies` (it was
  `features_from_documents`) only fills dataclasses.
- Delete the Python merge and validation. Turn the 2A and 2B comparisons into fixtures first.
  `BudgetConfig` is the one exception: it stays as the Python reader of the budget fields that
  were not ported.
- Make `LANDMARK_GROUPS` and `SETTINGS` lazy (section 3).
- Before the owner deploys, they check the server's local config with a command you provide. It
  prints document and key names only.

**Done when** the baseline is unchanged, including the flag-off volume-budget case; the ported
budget fields come from the core, with `BudgetConfig` the only Python reader left for the rest; a
missing, failing and slow binary each show a clear error on the settings page; one request makes
one config call; and the owner has measured the ODROID.

### PR 3A. Core resolves exercises and templates

**Do**

- Port: taxonomy, demands and their local overlay, collections, patterns, schemes, session types,
  selection tax, role quality, and slot roles (`generator._main_slot`, `_slot_role`,
  `_candidate_ids`, `_required_pattern_keys`).
- Output **one** exercise table, plus templates that refer to exercises by id. The table replaces
  three Python builders: `_candidate`, `_volume_projection_entry` and the one inside
  `build_schedule_document`.
- Drop `permitted_patterns`. It always equals the patterns of the slot's own candidates.
- Reject, naming the key: slots without `sets`, `essential` or `load_source`; malformed
  selection-tax rows, which are silently dropped today; exercises without `loadable`; unknown or
  duplicate exercise ids. An absent tax row still means unrated.
- Python does not use it yet.

**Done when** slots and exercise facts equal what Python exports for all five session types, and
each rejection has a test.

### PR 3B. Python uses the core for exercises and templates

**Do**

- Extend the 2C client. `templates.py`, `utils/exercises.py`, `utils/pattern_registry.py` and the
  other 3A parsers fill their objects from the core output.
- The editors (`pattern_admin.py`, `resolver_admin.py`, `store/exercise_admin.py`,
  `store/exercise_add.py`) validate the proposed document through the core **before** writing the
  file, and keep their messages next to the field. Comment-preserving writes stay in Python.

**Done when** the baseline is unchanged and editor tests show that an invalid edit leaves the file
untouched.

### PR 4A and 4B. Switch the other readers

Find them with:

```bash
grep -rnE "from_document\(|\.load\(\)|config_io\.(load|read)" strength_coach --include=*.py
```

- **4A:** `features/` and `domain/`.
- **4B:** `prescribe/`, `rules/`, `critique/`, `store/`, `web/`, `cli.py` and the rest. Then delete
  each `from_document` and `load` that nothing uses. Do not touch readers of documents that Python
  keeps (section 3).
- **4B guard:** a test that fails when a module outside the config client, `gather.py` and the
  editors reads a core-owned document. List allowed modules by name. `volume_budget.py` is on
  that list for `BudgetConfig`, the one Python reader of the unported budget fields (#156).

Rule evaluation itself (`rules/registry.py`) stays in Python; only its config comes from the core.

**Done when** charts, forecast, volume page and flag-off builds give the same values on the
synthetic store, and the guard passes.

### PR 5A. The session build takes raw config (schema v36)

**Do**

- The input carries documents, settings rows, athlete rows and the request.
- `prepare` starts with `config::resolve`, so later stages keep their present structures.
- `rust_export.build_document` stops sending policies, slots and exercise facts. The previous
  choice per slot becomes an exercise id.
- Keep an athlete-row boundary: `_history_document` still selects the sets.

**Done when** plans equal the baseline and the owner has measured the ODROID. No workout changes
here; a difference is a mistake.

### PR 5B. The other core modes take raw config (schema v37)

These also receive policy that Python has already resolved: `--schedule-only`, `--deload-only`,
`--context-only`, `--volume-only`, `--spinal-only`, `--continuity-only`, `--vbt-only`,
`--plan-only`, and the load catalogue (`request_catalogue`).

**Do**

- Convert each mode to the same config input. Convert and test one at a time.
- Then delete the projections in `rust_export.py` that nothing uses: the `_*_policy` and
  `_*_policy_document` builders, `_candidate`, `_volume_projection_entry`, `_undulation_config`.

**Done when** every mode gives the same answer as before on the synthetic store.

### PR 6. Full collections for accessory-only sessions (schema v38) — changes workouts

Today `minimum_session.build_accessory_template` cuts each pool to three exercises or fewer:

| Slot | Today | Full collection |
|---|---:|---:|
| Row | 1 (`dumbbell_row`) | 10 |
| Hip extension | 1 (`hip_thrust`) | 5 |
| Split squat | 1 (`split_squat`) | 5 |
| Arms | 3 | 13 |
| Vertical press | 3 | 8 |

**Do**

- The core builds the session from all non-essential slots of the four templates, merged by
  collection. That gives 23 slots today. Power slots stay last.
- Remove the narrowing and the one-slot-per-pattern rule from Rust builds. The flag-off resolver
  keeps its own.

**Known traps.** The narrowing was added for two reasons, recorded in its comments:

- With full pools, the old search dropped every workable session when most members had no load
  history.
- A slot could survive on an exercise with no load history, and the session then failed instead of
  leaving that slot out.

Test both in the core with a history that covers few exercises.

**Done when**

- builds succeed within the node budget and timeout on the corpus, with exclusions, injuries, short
  sessions and sparse history;
- excluding `dumbbell_row` gives another row;
- safety limits, dwell and ratings hold, and no exercise appears twice;
- the owner has measured the ODROID and **approved a before/after list of accessory sessions**.

If the search runs out of budget, fix the search. Do not narrow the pools again without asking.

### PR 7. Swaps and additions as a request (schema v39)

**Do**

- Send exercise, sets, reps, RIR, rest, importance and group shape. The core builds the slot, using
  the load-source and power rules now in `rust_export._forced_slot_document`.
- The core skips the session-level stages for such a request. Delete `_forced_slot_document` and
  `rust_prescriber._prune_to_forced_slot`.

**Done when** loads match the old path for every exercise in the corpus, including power,
bodyweight and non-loadable ones. Save those loads as a fixture before deleting the old path.

### PR 8. The core states the remaining results (schema v40)

Python still derives these after the core returns: `fallback_level`, `executable`, pending ratings,
why a slot was omitted, `load_factor`, load basis, top-set summary load and RIR, and the
calibration id. None changes an exercise, set, rep or load.

**Do**

- Add them to the output. Python copies them.
- Give calibration ids a new formula version. Do not touch saved rows.
- Test whether pending ratings can still block a workout start (`workout.py`) with Rust on. It
  looks impossible. If it is possible, stop and ask.

**Done when** saved plans are the same before and after, apart from calibration ids.

### PR 9. Close-out documentation

- This repository: `RUST-INPUT-OWNERSHIP.md`, `rust/README.md`,
  `RUST-RESOLVER-AS-IMPLEMENTED.md`, `RUST-VS-PYTHON-RESOLVER.md`, and this plan's status.
- Portfolio repository: `RESOLVER-DECISION-OWNERSHIP.md`, and the raw-or-resolved config question
  in `PHONE-TRAINING-RECORD.md`, now answered as raw.
- Move the roadmap entry to `ROADMAP-DONE.md`. Draft the checklist updates for #172 and
  StrengthApp#71 and ask the owner before posting.

## 6. Not covered

- Sending config to the phone, packaging the core for iOS, the Swift adapter and syncing a settings
  change made offline: StrengthApp#71.
- Choosing which past sets each calculation receives (`_history_document`). A later step could send
  all clean sets and let the core select.
- Retiring the flag-off resolver: #156. PR 2B records which volume-budget uses survive it.

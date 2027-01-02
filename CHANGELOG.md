# Changelog

## [Unreleased]

### Fixed

- A symptom reading, constraint or deload decision is now dated by the server's
  local day, not the UTC day of its stored stamp. West of UTC, one entered in the
  evening was treated as tomorrow's and ignored by that day's session.

### Changed

- **Prescriptions build faster.** A build on the ODROID takes about 2 s less (24-32 %),
  from cheaper fingerprints and history loading. The weekly volume panel also no longer
  runs a session forecast that it discarded. Plans are unchanged; stored input hashes use new recipe versions
  (`docs/technical/architecture/PERFORMANCE-PROFILE.md` §16).

- **The Rust resolver is on by default** (`rust_resolver.enabled: true`). A
  profile that never set it now prescribes in the Rust core, which needs a built
  `resolver-cli`; a stored `false` is kept. Off selects the Python resolver
  (issue #156).
- **Removed** the `python -m strength_coach.prescribe.core` developer command. It
  only rebuilt the Python path, so it failed with the Rust resolver on.

- **The rolling emphasis rotation is in `session-types.v1.yaml` (schema 2.2.0;
  wire schema v35).** `rotation` states the families, order, targets and window,
  and each session its `family` (bench sessions also `supports`). A locally
  edited file needs these keys or it is rejected. Behaviour is unchanged.

- **Rust mode: the core rechecks constraints when a workout starts (issue #157).**
  If it cannot answer, the start is refused; the phone gets 503 and retries.

- **Rust mode: items are built from the core's facts only (issue #157 C3, plan
  #158 step 9; schema v34).** The Python item builder no longer runs. The core
  states each basis' reference, set count, decay and plausibility finding.
  Swapped and added items gain the same e1RM provenance as generated ones.
  Deploying needs a rebuilt `resolver-cli`.

- **Rust mode: the core states the verdict and figures (issue #157 C2/C4, plan
  #158 step 8; schema v33).** Constraint vetoes, executability issues, session
  minutes, the load stack and summary intensity come from the core, in builds and
  web amendments. The load-stack report now names injury ceiling and per-lift
  adjustment, and editing an item refreshes its intensity. Deploying needs a
  rebuilt `resolver-cli`.

- **Rust mode: the core chooses velocity targets (issue #157 C1, plan #158 step
  7; schema v32).** The core states which targets each item carries and applies
  the exclusion list, now the `vbt.unreliable_exercises` setting (empty by
  default, as before). Saved targets are unchanged. Deploying needs a rebuilt
  `resolver-cli`.

- **Rust mode: the core shapes illness recovery sessions, and the weekly volume
  drop is off (issue #157 B4/B5, plan #158 step 6; schema v31).** The recovery
  choice is sent to the core, which sets the minimum session with no top set. A
  profile with the drop policy now gets the normal session instead of a refusal,
  the plan notes that the drop was not applied, and no drop confirmation is
  asked. Flag-off is unchanged. Deploying needs a rebuilt `resolver-cli`.

- **The Rust core now chooses which session to build (issue #157 B2/B3, plan #158
  step 5).** With the Rust resolver on, the web build and preview, the phone
  worker and both CLI paths ask `resolver-cli --schedule-only`, including for the
  accessory-only fallback when no main lift is eligible. One difference from
  the Python scheduler (still used by the programme forecast): a blocked bench
  session gives way to the other bench session when that one can be trained.
  Flag-off is unchanged. Deploying needs a rebuilt `resolver-cli`.

- **The Rust core now shapes accessory-only sessions (issue #157 B1, plan #158
  step 4; schema v30).** With the Rust resolver on, Python sends the whole
  accessory pool and the dated pattern history; the core picks the slots and
  fills them with its accessory fill rule. Sets can differ from before: fill
  goes round-robin to accessory-role, non-power slots, after any under-MEV
  addition, within the volume, MRV and spinal caps. Flag-off is unchanged.
  Deploying needs a rebuilt `resolver-cli`.

### Fixed

- **Changing a plan no longer lets Python re-decide the Rust core's prescription
  (issue #157, plan #158 steps 0-3).** With the Rust resolver on:
  - a swap, an addition and the offline load catalogue keep the plan's deload
    (schema v28);
  - a swapped top-set or back-off lift gets its group loads from the core, Python
    no longer resizes groups after the core, and a web swap of such a lift to one
    with no history is no longer refused (schema v29);
  - web amendments take warm-ups from the core (`resolver-cli --plan-only`),
    including after the athlete's own load change.

  Guard tests in `tests/test_rust_ownership_guard.py` fail if these Python
  decisions return; the rest of #157 is still listed there as expected failures.
  Flag-off behaviour is unchanged. Deploying needs a rebuilt `resolver-cli`.

### Added

- **Read-only deload in the Rust core (Rust resolver flag-on).** The
  programme header now derives its deload state in the Rust core from a
  narrow deload-only document (only the raw rows and resolved policy the
  derivation reads), run through the existing one-shot `resolver-cli`
  (`--deload-only`) with no selection search, no daemon and no cache.
  The core runs the identical derivation `prepare` runs in a session
  document, corpus-checked for exact equality. A missing binary, timeout
  or core rejection fails clear; flag-off display is unchanged and
  prescription stays on the full one-shot document. See `rust/README.md`
  ("Read-only deload (issue #126 item 1)").

- **Web deployment script.** `tools/deploy_web.sh` requires a clean service
  checkout, fast-forwards its current branch to its upstream (unless
  `--no-sync`), rebuilds the locked release `resolver-cli`, restarts
  `strength-coach-web.service`, and waits for the health endpoint; it then
  restarts `strength-intelligence-mcp.service` (unless not installed or
  stopped) and waits until it is listening;
  `--install-deps` also reinstalls the Python requirements and editable
  package. See `docs/technical/features/WEB-UI.md`.

### Changed

- **The accessory-session set cap is applied in the Rust core flag-on
  (issue #155).** An accessory session fills slots to the per-slot cap and
  the under-MEV top-up could then add a set above it, which Python cut
  after the core had already counted it in volume, spinal cost and time.
  The core now caps first, so those facts match the prescription and a
  deload or other reduction starts from the capped count. No schema
  change; flag-off is unchanged.
- **Pre-build deload questions come from the Rust core flag-on
  (issue #126).** The CLI `run` prompt, the web prescribe, decision and
  postpone routes and the iOS/pre-generation plan-request gate no longer
  run the Python deload triggers when the Rust resolver is on, and fail
  clear if the core cannot answer. CLI `run` also no longer selects a
  no-deload build from the Python answer: previously a trigger only the
  core saw (for example under a lowered profile spinal cap) was skipped
  on the CLI while web and iOS applied it. Flag-off still uses the
  Python helpers.
- **Local-deload cards and CLI `deload status` come from the Rust core
  flag-on (issue #126).** `resolver-cli --deload-only` also returns
  `local_standing`: the regions whose local deload qualifies, even when
  the spinal trigger or an accepted scheduled deload takes precedence.
  `deload status` now also reports an active spinal deload, which it
  previously never printed. The programme forecast stays on the Python
  path by owner decision.
- **No Python spinal/continuity derivation on the flag-on prescription
  path (schema v27, issue #153).** The core now states the emitted
  session's final weekly spinal exposure (`diagnostics.spinal_week`:
  week, scaled cost at final sets, cap, exposure mix), and flag-on
  finalisation renders the descriptive `spinal_cap` block and the
  `SPINAL_CAP` validation issue from it; rule evaluation in the Rust
  build excludes the Python `weekly_spinal_cap` predicate (other
  verdicts the adapter consumes still evaluate, so the policy outcome
  no longer counts a Python spinal verdict). A missing/malformed fact
  fails clear — no Python fallback. Flag-off is unchanged: the Python
  predicate/helpers remain its path (and the offline audit checker's),
  the Python continuity fit remains flag-off-only, and retrospective
  model validation stays a Python diagnostic by decision. See
  `rust/README.md` and
  `docs/technical/methodology/RUST-RESOLVER-AS-IMPLEMENTED.md`.
- **Exact load catalogue (schema v26, issue #137).** Flag-on iOS
  issuance now requests the load catalogue in the same Rust resolver
  call and stores the returned `load-catalogue/v2` exact table
  (load + effective RIR per exercise x essential/accessory x
  reps 1-20 x RIR 0-5, set cap/delta, erector dose, availability
  with typed refusal reason, VBT targets by rep count) in
  `ios_issued_plan.load_catalogue_json`; the phone is lookup only.
  The v1 scalar catalogue failed its exactness gate against forced
  substitution (2026-12-31), so the Python builder remains the
  flag-off path only and is never called on the Rust path.
  Catalogue failure is best-effort: a typed error beside a resolved
  plan, never a failed plan. Web/preview/what-if builds never
  request a catalogue. The app decodes both v1 and v2; merge the
  app change before this one. See `rust/README.md` and
  `docs/technical/methodology/RUST-RESOLVER-AS-IMPLEMENTED.md` §6.3.
- **iOS load catalogue build.** Building the offline load catalogue now shares one
  `StoreView`, `DerivedInputs`, `RuleContext`, VBT calibration and pattern
  registry across all taxonomy exercises instead of rebuilding the derived inputs
  for every exercise. On the live account (2026-12-30, hinge) the catalogue fell
  from ~319 s to ~22 s.

**Rust authority and VBT target calibration (schema v25).** The
flagged Rust path no longer runs the independent Python validity
preparation/check; the core returns the candidate facts conversion
needs. The core also computes the complete VBT target ladder once for
its per-lift velocity component and for the output, and flag-on plan
target stamping and the Web VBT status page use that result instead of
Python calibration. The Web VBT status page now sends a narrow VBT-only
input (session date, VBT rows and e1RM/VBT policies) and uses a
lightweight clean-set count, so it no longer builds a full resolver
document or loads a RuleContext. One resolver build now shares a single
clean-set read across its history, context, exposure and minimum-shape
consumers, and cached supersets answer narrower date/exercise filters by
slicing. The flagged exporter now derives its history block from that
loaded clean-set frame instead of querying it again, collection parsing is
memoised per build, and plain canonical JSON is encoded directly with
byte-identical output. The Python resolver (flag off) still uses the old
calibration. On the ODROID host, cold standalone previews of live data
(2026-12-30, median of three fresh processes) fell from 16.7 s to 7.0 s
(accessory) and 22.5 s to 10.5 s (hinge); the VBT status page fell from
7.3 s to 1.1 s (median of three fresh-process runs). See
`rust/README.md` and `docs/technical/methodology/RUST-RESOLVER-AS-IMPLEMENTED.md`.

- **Prescription build latency and timing.** The flagged Rust build now
  passes its already-loaded training history into the rule context
  instead of loading it again, and the validity gate and conversion share
  one prepared input document instead of deriving it twice. The web
  prescription job reports its wall-clock `build_ms` in the polled job
  metadata, and the Workout result displays it; the timing is
  display-only and never part of the prescription payload, cached plan
  or start request. See
  `docs/technical/features/WEB-UI.md`.
  The runtime validity gate and its preparation were later removed by
  the schema v25 authority change above.

- **Rust resolver search hot path.** Leaf key evaluation now skips the
  spinal and required-pattern checks the DFS has already proved, reuses
  precomputed required-pattern coverage and matching buffers, and avoids
  per-slot role-class vectors and per-pair string formatting in the
  seeded tie hash. The last unit's pure leaf keys are also evaluated in
  parallel with Rayon and folded in option order; DFS order, node-budget
  accounting, pruning, node/leaf counts and output documents are
  unchanged. On the ODROID host, a 250,000-node/149,853-leaf budget-bound
  real session fell from 8.14 s to 2.91 s (median of three alternating
  runs, byte-identical output), and a 242,254-leaf session from 9.84 s to
  3.02 s. Whole-branch parallelism would change budget-bound results and
  is not used; parallelise independent prescriptions or jobs for that.
  See `rust/README.md`.

- **Explicit accessory-only/minimum sessions resolve with the Rust resolver flag-on
  (schema v24), and minimum trimming is exercise by exercise.** Selecting the
  `accessory` session type, or accessories-only on a normal type, no longer fails
  flag-on: the adapter shapes the synthetic cross-template accessory pool to the
  requested target (explicit minimum target or profile maximum) and the Rust core
  searches the shaped slots under the typed `accessories_only` request, omitting
  injury/veto-emptied slots and failing typed-infeasible if all empty. Minimum
  trimming on both paths now concentrates set cuts on one exercise at a time in
  reverse order (to zero/gone, then the next, stopping when the target is met)
  instead of thinning every accessory to the floor. Decision `DEC-MIN-03`.

- **YAML configuration parsing uses LibYAML when available and caches session-type
  documents.** The shared YAML loader now uses PyYAML's `CSafeLoader` with a `SafeLoader`
  fallback, and the session-types document is parsed once per body instead of on every
  finalist validation. Read-only config loaders for modalities, measurements, relative
  strength, config inventory, symptom attribution and the exercise editors use the
  stamp-keyed parse cache. On the ODROID host, parsing all 47 shipped config files drops
  from 3.93 s to 0.53 s, and repeated hinge-day lookups drop from ~370 ms per call to a
  cache hit after the first 52 ms parse. No YAML files are pre-generated. See
  [PERFORMANCE-PROFILE.md](docs/technical/architecture/PERFORMANCE-PROFILE.md) §15.

- **Seeded dwell ordering on both resolver paths (issue #113 stage 3).** Candidate ordering
  is algorithm-owned: structural class (known history first), then a candidate-stable seeded
  weighted draw; collection and catalogue order no longer rank candidates. One session seed
  is shared by the Python resolver and Rust core (`rust_resolver.seed_override`, then the
  stored snapshot seed on regeneration, then fresh entropy), stored and reused, and included
  in the `prescription-input-v8` fingerprint. Final comparisons keep the role-quality
  hierarchy, then rank cost (Python sums each chosen option's position in its unit's ordered
  list; Rust sums candidate dwell ranks), then the seeded assignment key, then canonical
  order. The Python beam escalates a truncated search with no feasible finalist (up to two
  retries: width x4, evaluation budget x4, candidate cap x2) and records the configured and
  actually used beam limits plus the attempt count. Reference-generator-only score settings
  (`resolver.tie_break`, `resolver.coverage.*`, `resolver.weights.*`) are retired; the
  test-only reference path uses frozen defaults, and the seed override moves to the Resolver
  settings group. Rust input schema v22 supplies the host's mutable
  `exercise_dwell_state` count in `history.dwell_counts` (raw, no modulo), so dwell counts
  match Python and imported history does not enter the counter. Decisions `DEC-RESOLVER-52`,
  `DEC-RESOLVER-53` and `DEC-RESOLVER-54`.

- **The generic injury ceiling now skips the back-flare owner automatically.** `load_ceiling.excluded_regions` is removed from `config/injuries.v1.yaml`, from the profile settings/UI and from the Rust input document. The Rust core skips `safety.flare_policy.back_region` when deriving the per-lift injury ceiling, and the Python load guard skips the effective back-flare region, so changing the Back-flare region moves the ceiling exclusion with it; double treatment and an exclusion with no owner are no longer representable. The old YAML and settings keys fail fast, and no compatibility shim is kept for the removed wire field. Flag-off Python keeps its fixed `low_back` back-flare semantics. Decision `DEC-RESOLVER-51`.

- **Resolver collections replace slot-keyed candidate maps (issue #113 stage 1).** Template
  slots reference a named collection in `config/catalogue.v1.yaml`. A collection defines
  only a role and patterns; membership is derived from taxonomy pattern + `session_roles`
  (now `primary`/`support`/`accessory`/`power`) — exercises are not re-listed under
  collections, and membership is stored in canonical order (pattern name, then exercise
  id) while the resolver owns selection ordering. Every exercise now carries a session
  role, including the former exclusions; `bench_press_narrow` also carries `primary`. The
  slot default is fixed-template/display only (an omitted default falls back to the first
  canonical member) and the resolver ignores it. The former
  `allowed_patterns`/`allowed_families`/`slot_pools`, catalogue `pools:`/`slots:` and
  generated `variants.v1.yaml` are removed. Every exercise now carries a session role, so
  collections intentionally widen beyond the former explicit pool lists; `bench_press_narrow`
  gains `primary`, and the power jump slots now share one `power_jump` collection (box jump,
  broad jump, depth jumps and jump squats) instead of singletons. The coarse pattern-family
  layer is removed; `config/patterns.v1.yaml` keeps enablement plus explicit
  `power_patterns`. Session-template, catalogue, resolver-policy and pattern-registry
  schemas move to `2.0.0`; the Rust input schema moves to `17`, removing the retired
  candidate/previous-choice `family` field; prescription inputs to `prescription-inputs-v10`. The Exercises
  UI edits session roles and shows derived membership read-only; slot-to-collection
  references are template YAML validated on save. Seeded ordering is a later stage and is
  not included.

- **Volume-key role-quality grouping replaces `LIFT_GROUPS` (issue #113 stage 2).** The
  code-owned lift-group family map is deleted; specificity is exact lift → same pattern →
  another permitted pattern, and complementarity/redundancy/coverage compare pattern and
  volume target key (primary-muscle overlap remains redundancy's partial-overlap input
  only). The pattern → volume-key mapping is now configured as `volume_key` per pattern in
  `config/patterns.v1.yaml` (required, no code default, editable in the web Patterns
  panel); `volume_target_key()` only looks it up. `primary_compound` is the single compound
  classification — the volume-budget cap floor and stimulus rubric no longer fall back to
  `main_lift`. Optional accessories are structural `choose_one` groups selected jointly in
  Python; the programme review groups by volume key and shows the `choose_one` structure.
  Four accessory collections are widened by adding patterns (row +rear-delt pull, pull-up
  +lat isolation, vertical press +shoulder abduction/isolation, split squat +knee
  extension); main/support collections are unchanged and the unilateral-hinge/hip-extension
  overlap is deliberately excluded. Rust input schema `20` (candidate/previous-choice `lift_group_family`
  removed, merging the issue #98 PR 1/2 core derivation at schemas `18`/`19`), role-quality snapshot `role-quality-v4`, prescription inputs
  `prescription-inputs-v11`. Accepted consequence: optional pushups/kettlebell swings may
  be judged covered by main horizontal-push/hinge work.

- **App-owned background jobs replace the systemd timers.** `strength-coach-web` now starts an
  in-process scheduler thread backed by `scheduled_job` (migration `0100`). Analytics
  maintenance and cardio linking are triggered by their existing source/revision events, each
  with a daily safety pass; the 02:00 Europe/London plan pre-generation remains calendar-scheduled
  inside the worker. Due state, leases, bounded retries and quarantine are durable and inspectable
  with `strength-coach jobs status` / `jobs retry`. The analytics build yields between batches on
  the shared CPU slot. The analytics-maintenance, cardio-link and plan-pre-generation systemd
  timer/service files and the analytics `ExecStartPost` hook were removed.


## [2.3.1] — 2026-12-22

Version 2.3.1 is a same-day follow-up to 2.3.0. The optional release suite's slow
`test_scheduled_deload_is_suggested_not_applied` now expects the three-set main lift introduced
by the three-set programme change, so the release gate passes. The v2.3.0 tag exists but its
release workflow failed before publishing a GitHub Release, and protected release tags are not
moved; 2.3.1 is the published release for the v2.3 line. No schema migration or training-policy
decision changes.

## [2.3.0] — 2026-12-22

Version 2.3.0 aligns the portfolio, backend and iOS repositories on one release line: the same
code is tagged `v2.3` in the portfolio and the client, and `v2.3.0` here to match
`pyproject.toml`. Alongside the entries below, this release adds pause/resume-aware execution
analytics, the read-only AFC-5a rolling gate monitor, per-exercise setup notes for the iPhone
workout screen, atomic migration safety and partial-set validation, idempotent pairing and watch
mint retries, preserved offline replay across re-pairing, and transactional web/CLI write paths.
Migrations 0095–0099 add stuck-job recovery, plan validity fingerprints, recovered-session
provenance, per-exercise setup notes and iOS pairing receipts.

### Added

- **Manual workout recovery (strength-app#6).** A session performed after its issued plan
  was refused at start (expired, superseded/invalidated, consumed by another workout, not
  executable, not bindable, or the plan row gone) can be committed by the phone to
  `POST /api/ios/v1/workouts/manual-recovery` (phone-only, preserved-pairing aware,
  `manual_recovery` capability following the mutation switch) instead of being lost. The
  server recomputes eligibility, never mutates the original plan row, and creates the
  completed session atomically under a fresh workout id (migration `0097`:
  `workout_session.provenance` plus recovered-from/execution/payload-hash columns with a
  unique partial index on the recovered execution). Recovered training counts in history,
  volume, fatigue, progression/e1RM, rotation, dwell and derived analytics, but makes no
  adherence claim: adherence is unavailable with reason `manual_recovery` and recovered
  sessions are excluded from adherence analytics, observations comparable sessions and the
  role-quality previous-plan reads.

- **Daily 02:00 workout pre-generation and plan invalidation (strength-app#5, Phase 1).** A
  systemd timer (`deploy/strength-plan-pregeneration.*`, explicit Europe/London, persistent
  catch-up) runs `ios pregenerate`, ensuring a valid plan for today per active phone pairing
  through the same server-owned default request path the app uses; illness, scheduled-deload and
  drop confirmations are never answered for the athlete. Ready plans now stay startable until the
  later of `ready_at + 1h` and 22:00 Europe/London on `for_date` (the fixed
  `issued_plan_ttl_seconds` is retired), and each plan carries a validity fingerprint
  (migration `0096`): a plan-affecting settings/config/generator change supersedes the live plan
  without regenerating it, while history, readiness and logging today's workout do not
  invalidate.

### Changed

- **Profile-backed settings defaults moved to `config/settings-defaults.v1.yaml`, and the resolver is enabled by default.** The 42 code-defined defaults now come from one committed file; a new settings profile starts with deterministic session generation on, while an explicit `resolver.enabled: false` still selects the fixed-template path. Existing profile overrides remain authoritative, and a prior profile's personal values are not promoted into the committed defaults.

## [2.2.1] — 2026-12-18

Version 2.2.1 is a same-day follow-up to 2.2.0. The optional release suite's volume-budget
modality test now passes an explicit effective date, so the release pipeline no longer depends
on the calendar day it runs. It also includes the Phase 5A monitoring closeout merged into
development after the 2.2.0 tag: the review due date and monitoring copy now record that Phase
5A closed without Phase 5B. No schema migration or training-policy decision changes.

## [2.2.0] — 2026-12-18

Version 2.2.0 aligns the portfolio, backend and iOS repositories on one release line: the same
code is tagged `v2.2` in the portfolio and the client, and `v2.2.0` here to match
`pyproject.toml`. The schema changes are migration 0091 (illness episodes), 0092 and 0093
(removing the retired readiness-acknowledgment and symptom-settled columns), and 0094 (server
identity).

Release-defining changes since 2.1.0:

- **The prescription core builds from a versioned input document.** The build path reads an
  injected read-only store view and carries its dated, configuration and resolver inputs in one
  document; a document reader and replay, a frozen prescription document, a standalone `prescribe`
  CLI with a parity harness, document-build caching and fingerprint work make the core runnable
  and testable without the live store. The validity guard returns calibration targets per
  evaluation, and stable prescription errors carry a structured decision payload.
- **Injury, deload and weekly-volume decisions are explicit.** Lifts can provoke a region without
  loading it, injury-aware candidate ordering and working-set caps apply to active injuries, and
  an accessory-only plan is issued when no main lift is eligible. Scheduled deloads are decided
  before a workout is requested, and the weekly volume cap and its drop branch are previewed and
  applied in the budget.
- **Illness episodes replace the retired readiness model.** Readiness is removed from the
  resolver, web UI, web API, iOS API surface, import and reports; illness episodes now carry the
  state used by Today, bodyweight logging and the UI. Migrations 0092 and 0093 drop the retired
  columns.
- **iOS reference data and late execution work are more robust.** The exercise reference library
  is served as one bundle with deltas and conditional reads, keyed by server identity. Late
  additions are accepted inside the reconciliation window, a closed window answers 409 rather
  than 400, and a set correction counts as activity. VBT reports why a rep count has no target.

Full details are in the history below and in the repository history since v2.1.0.

### Added

- **A lift can provoke a region without loading it.** A region may now declare a third `links.irritants`
  clause for a position that irritates it while the lift does not load that region; the low-bar
  competition squat is seeded against the shoulder. A provoked lift is excluded at any active
  reading (level 1 included), adds no loaded or tolerated-session evidence and never enters the
  deload scope, and the Athlete → Injury table, the region payload (`irritant_exercises`) and the
  CLI report it as `provoked by` (`DEC-INJURY-10`, `ASSUMPTION-61`).

## [2.1.0] — 2026-12-05

Version 2.1.0 aligns the portfolio, backend and iOS repositories on one release line: the same
code is tagged `v2.1` in the portfolio and the client, and `v2.1.0` here to match
`pyproject.toml`. The only schema change, migration 0090, is additive (one nullable column), and
no existing field changes shape.

Release-defining changes since 2.0.0:

- **A no-session plan request keeps the reasons it failed.** The issued-plan row stores the
  per-session reasons and recovery suggestions (`error_details_json`, migration 0090) and the
  current-plan error object returns them for `no_session_available`; a client that predates the
  fields still reads code and message.
- **Progress reports the current symptom reading per region.** The dashboard lists each region's
  latest reading and retires a region whose latest reading is "none", so clearing a symptom no
  longer leaves a superseded severity on screen.
- **The resolver reports non-injury omissions and can fall back to a lower-body session.** A build
  that loses a support slot now says why and can still issue a session; injury-modified minimum
  sessions and their no-session errors are reported rather than silently absent.
- **Regional reactive deloads follow the athlete's attribution.** With `reactive.local.scope:
  attributed` the deload narrows to the attributed lift and falls back to the region map
  (`DEC-PROGRAMME-15`).
- **Training intelligence goes deeper without new authority.** A chat turn can request one
  capability, fetch the weekly review, chain a bounded second fetch, and every dossier block is
  condensed to a prompt budget; model-computed numbers stay inside the labelled estimate block.

### Added

- **Labelled model estimates on the web intelligence surfaces.** `POST /api/intelligence/narrate`
  and `/chat` return an additive `estimates[]`: the model may state a number it computed, but only
  inside that channel, with the server filling `model` and `generated_at` and, for `e1rm_kg`,
  `readiness.score` and `load_kg`, resolving the authoritative value when the facts agree.
  Narrate and Chat render a labelled **Model estimates — not used for your plan** block with the
  authoritative value first and a per-browser opt-out under Settings → Appearance. No rule,
  prescription, write or API field reads the array; no migration or new table. (`ADR-INT-025`)

### Changed

- **An ungrounded prose number in narration is a warning, not a failure.** The narration answer is
  returned with an **Unverified numbers** warning and the number is excluded from the estimate block;
  previously the whole narrative was rejected. Chat keeps the same warn-and-display behaviour.
  (`ADR-INT-025`)

### Fixed

- **A rep-count gate no longer also reports an effort-band failure.** When a set's rep count
  had no target of its own, the comparison still tested its actual RIR against the frozen
  target band from another rep count, so one set could read "Actual RIR is outside the
  target's calibration band" and "No calibrated target exists at the rep count this set used"
  at once. The effort check now runs only against the target resolved at the reps actually
  used; the raw RIR is still reported, and a rep-gated set gets no within/outside-band verdict.
  (`DEC-VBT-11`)

### Changed

- **RIR 4 now counts as a comparable effort for fitted targets.** The target is still issued
  for the 2–3 band, but a line or pooled target carrying an RIR coefficient compares a set at
  RIR 4 through that coefficient, because the calibration fit spans RIR 0–4. RIR 5+ and RIR
  below the band stay excluded, and a flat median target stays limited to its band.
  (`DEC-VBT-12`)
- **A load slightly outside the fitted range is now a bounded extrapolation.** Up to 10 % past
  a line's fitted range the prediction is comparable with a distance-widened band
  (`line_extrapolated`, capped at 0.15 m/s). Between 10 % and 25 % the frozen rep-count median
  band is the fallback (`median_fallback`); beyond both, or with no median band, the set stays
  `load_outside_fitted_range`. Extrapolated and median-fallback sets form separate evidence
  cohorts. (`DEC-VBT-13`)
- **Athlete → VBT now shows calibration status and edits the policy.** The new read-only
  `GET /api/vbt/status` reports window coverage, effective targets and method internals; the
  page edits the profile-backed VBT keys with an effective date and a required reason, marks
  overridden keys, previews the before → after diff, and filters the status table by lift and
  rep count. The VBT group is excluded from the generic Settings profile
  editor so there is one editor.
- **VBT policy is now profile-backed and frozen per plan.** The recency window, sample/load
  gates, bounded-extrapolation margins and the RIR interpolation ceiling are settings-profile
  keys with the previous code values as defaults (method 2.3.0). The analysis policy is frozen
  into each target, so a later settings change cannot move an old verdict. (`DEC-VBT-15`)
- **Calibration now uses the last 84 days, with all history as a per-lookup fallback.** The
  recent window tracks a changing strength level; a lift or rep count with no target there
  falls back to the full history rather than losing the target. The target's
  `vbt_calibration.window_start` records which frame produced it, the plan note records
  `window_days`, and the calibration method is 2.2.0. (`DEC-VBT-14`)

## [2.0.0] — 2026-11-25

Version 2.0.0 aligns the portfolio, backend and iOS repositories on one release line. This
changelog and the shared plan/contract documents now name 2.0.0; the earlier 1.7.x tags remain
the historical record for those releases.

Production, 2026-11-25:

- **Readiness metric registry.** The readiness score now reads an append-only, date-effective
  `readiness_registry` (migration 0081) rather than a mutable settings row. The seeded version
  reproduces the previous score bit-exactly on 1,021 readiness/override dates; migration 0082
  opens `readiness_entry.field`. Settings, the CLI and the API edit enabled metrics, weights,
  baselines, the minimum-field rule and the wearable blend, and `readiness registry define`
  creates a brand-new input (definition + version atomically). The obsolete `score.*` config was
  removed, and the old `/api/readiness/settings` surface is gone.

Production, 2026-11-22 (display-only):

- Session detail shows Apple's average and peak heart rate from the linked workout, on the web and
  on the phone, plus a per-set heart-rate recovery value (`hrr60_bpm`) labelled with its caveat:
  the metric tracks set effort, not recovery, so it is displayed and never used. Session detail
  also reports recovery from the final set at one and two minutes, anchored to that set rather
  than to the finish tap. The Today view
  carries a review card that reports the measurement and prompts a re-run once 15 watch sessions
  exist, then every 12 weeks.

## [1.7.0] — 2026-11-18

Longevity assessment end to end: aerobic adequacy against the WHO 150–300 reference as context,
VO₂max status with its date and currency, per-pattern volume headroom, sample-based time-in-zone, a
separate health-data consent on the phone, and advisory prose from the configured model. No
migration, no notification, no cardio impulse.

### Added

- **Longevity assessment on the cardio summary.** `GET /api/cardio/summary` and the phone's
  authenticated activity route now carry an `assessment` block: the last completed week's
  moderate-equivalent minutes against the WHO 150–300 reference **as context**, the current week's
  progress with the days left, and the latest VO₂max with `current`/`stale`/`absent`. It abstains
  (relation `unknown`) when fewer than half the week's minutes are classified, and nothing reads
  cardio to change a prescription (`DEC-LONGEVITY-01`). Optional `tiz=1` and `patterns=1` add
  sample-based zone minutes and per-pattern volume headroom. No migration, no notification, no model.
- **The web Longevity panel now leads with the assessment.** The 4-week average sentence is
  replaced by the completed week against the reference, with unclassified minutes named, and a
  **Write the summary** button that calls `/api/intelligence/narrate` on demand and labels the
  model that wrote it. Nothing is generated until asked.
- **`get_longevity_assessment` capability** (MCP tool 11, `GET /api/ios/v1/intelligence/longevity`,
  and the chat/ `training_data` catalogue): the same facts as a versioned envelope with
  `privacy.class: health`, abstaining to `insufficient` when classification is thin and `no_data`
  when the week is empty. It returns no advice and no prose.

### Fixed

- **Time-in-zone loads only the workouts in its window.** It read all 590,000 heart-rate samples
  to answer a 28-day question; scoping the query to the 25 workouts in the window took the ODROID
  figure from 11,078 ms p95 to 191 ms, and the block is now cheap enough for the panel it was
  built for.
- **The readiness recovery series prefers a complete night over a newer partial one.**
  A query window that started or ended mid-day computed a valid-looking median from part of the
  night, and the value-keyed sample id let it supersede the complete night; the series now
  prefers the row computed from more samples before recency.
- **Pre-cutover manual and imported HRV no longer override the recovery night.** A manual HRV
  entered before 2026-11-18 measured the old newest-sample definition, and the imported
  readiness HRV column is that same definition; readiness now takes HRV only from the recovery
  series or from a manual entry recorded after the cutover, and a day with neither has no HRV.
  Manual precedence for every other readiness field is unchanged.
- **The 7- and 28-day cardio windows end at an explicit `as_of`.** The windows hung off the
  last workout, so "last 7 days" excluded every day since the last session; they now end at
  `as_of` (default today, Europe/London), empty weeks are present at zero, and the reference
  date is injectable for determinism.

## [1.6.0] — 2026-11-17

### Added

- Cardio stage: Apple Health history is promoted offline (1,430 workouts, 599,927 samples, 399
  VO2max estimates), the phone syncs incrementally afterwards, and workouts are linked to training
  sessions in two tiers. 326 sessions carry heart rate, active energy and true duration.
- Analytics and dashboards: WHO-equivalent minutes under a MET-then-HR cascade, coverage by year,
  resistance share reported separately, time-in-zone for the 275 continuity-eligible workouts,
  /api/cardio/summary, an activity panel with per-workout Hide, and an iOS overview behind an
  authenticated route.
- cardio_exclusion, external_workout.srpe, and the corpus tables (migrations 0064-0068).

### Changed

- The longevity review reads the imported corpus instead of cardio_log.
- Per-item tolerance on both activity routes: one bad sample or metric no longer rejects a batch,
  and rejected counts make a partial write visible.
- Workouts dated before history_cutoff are rejected server-side rather than trusted to the client.
- idx_health_sample_kind dropped after the query plan showed it chosen for the per-workout lookup
  and then filtering ~590k rows (0070).

### Removed

- cardio_log, the Cardio entry form, GET/POST /api/cardio (now 410), the cardio CLI command and
  append_cardio (0069, DEC-CARDIO-19).

### Changed

- **A one-step readiness drop no longer removes the top set** (`DEC-RESOLVER-14`). The top-set
  RIR is capped at `resolver.top_set.fallback_above_rir` instead of falling back to straight
  sets, so a low score or a sleep/energy trigger keeps one top set at the ceiling and hands the
  raised RIR to the back-off sets. A two-step readiness drop, a continuity gap or a back flare
  still falls back, and deload, taper, eligibility and set-count/load vetoes are unchanged.
  Settings now labels the key "Top-set RIR ceiling".

## [1.5.0] — 2026-11-15

Read-only training intelligence end to end: the deterministic capability layer, the standalone MCP
server (ten tools, three resources), the additive iOS REST facade, the weekly review, server
narration, the web/CLI narrate view and the server/web chat over the deterministic fact dossier.
No training decision, prescription, readiness rule or schema changed; retiring the minimal selector
leaves one model surface.

### Added

- **Side Plank and Chinese Plank are separate exercises** (`DEC-VARIANT-04`, pattern clause
  corrected by `DEC-VARIANT-05`). `plank` keeps Regular and Front Plank and gains
  `primary_muscles: [abs]`; `side_plank` is a `core_isometric` trunk hold with
  `[abs, erectors]`; `chinese_plank` is a `hip_extension` hold with `[glutes]`. All three still
  record seconds. Migration `0060` rewrites the identity of previously imported rows by their
  raw logged name and records each change in `exercise_remap_log`; the raw rows are untouched.

### Fixed

- **Exercise overrides ported into the canonical taxonomy.** `config/exercises/overrides.v1.yaml`
  is now empty: the rack-pull `e1rm_applicable`/`primary_compound`/muscle entries and the
  competition-squat and conventional-deadlift muscle lists live in `taxonomy.v1.yaml`. The
  effective catalogue is unchanged (a field-by-field comparison before and after matches, with
  `spinal_cost` now written as an integer), and the generated programme and workout blocks were
  regenerated.

- **Adding an exercise in the web UI no longer fails silently.** A blank ID returned without
  sending a request or showing a message; the dialog now states the required format, native
  validation messages appear inside the dialog, and the pattern select is rebuilt from the
  catalogue when it has not loaded yet, so a required field can no longer block a save with no
  explanation.

- **Productivity is editable from a History correction.** The correction form, the API body and
  `history.edit_session` now accept `productivity` (1-5); it is validated, written append-only
  to `session_feedback`, and the History detail reads the latest non-null value per field through
  `session_feedback.merged`, so a later row that records only sRPE no longer hides an earlier
  duration, note or productivity.
- **Time-based exercises are labelled in seconds.** History detail and the correction form show
  "Seconds" for sets whose `reps_unit` is `seconds` (plank, carry) instead of "Reps". The
  stored value was already seconds (`rep_semantics: seconds`); only the label was wrong. The
  live-workout set form and the set-edit dialog follow the selected exercise: `GET /api/exercises`
  now returns `time_based`, and the label switches to "Seconds" for a timed movement instead of
  the generic "Reps / sec".
- **The bench+hinge support lift may be the trap bar** (`DEC-SPINE-09`, superseding the
  support-lift clause of `DEC-SPINE-05`). In resolver mode `bench_hinge.hinge_support` is now a
  two-candidate pool, sumo first (default) and trap bar second; role, sets, reps, RIR, rest, the
  e1rm load source and the flare scope are unchanged, and the fixed template still prescribes
  sumo. The trap bar carries the lower spinal cost (2 against 2.5), so the substitution cannot
  raise the weekly cap.

## [1.4.1] — 2026-11-14

### Fixed

- **The portability acceptance test no longer invokes the retired rubric loop.** It called the
  removed `review` and `calibrate` CLI commands and failed the optional release suite with
  `SystemExit 2`; import/run independence is still asserted, and historical marks stay read-only
  through `GET /api/review/<session>` (`DEC-EVAL-09`).

- **The completed-workout summary is fast enough for the native report.** The summary now runs
  inside `queries.clean_sets_snapshot`, so its sections share one read of the same window
  instead of querying the set table seven times, and relative-strength ratios are computed only
  when the caller renders them. The iOS facade passes `include_ratios=False`, because each
  ratio walks the whole lift history and the native report does not display them; `ratios`
  stays present as an empty list so the payload shape is unchanged. On the current database this
  takes the native report from ~13.3 s to ~7.0 s, which is what was exceeding the phone's
  request timeout and surfacing as a client reset (the server logged the aborted writes as 500s).
  No metric, schema or prescription change.

### Changed

- **AFC follow-ups are tracked as review tasks.** `afc_device_acceptance` (physical iPhone
  acceptance of the session report and its observation) and `afc_5a_historical` (AFC-5a
  historical analysis, waiting until 2027-01-23) now appear in the periodic-review panel like the
  Phase 5A gate. Neither starts work by itself.

- **One deterministic observation on the completed-workout summary.** `workout.summary()` now
  carries an optional `observation` — the strongest qualifying claim among RIR deviation,
  unperformed prescribed slots and velocity sets outside the calibration band — with the usual
  evidence envelope, or `null` when nothing qualifies. The web end screen renders it; it is the
  first-class input the future LLM context builder serialises (`DEC-AFC-08`).

- **AFC-3 closed at its first cut; excluded sessions are now reported.** `GET /api/observations`
  counts imported, abandoned, technique, voided and adherence-unavailable sessions per category
  and lists each in `abstain` with a reason, so a thin comparable sample is explained rather than
  silent. The deferred second cut (stagnation, stable-effort improvement) moves to AFC-5 scoping
  (`DEC-AFC-07`).

- **AFC-4: one coaching nudge and a programme-KPI panel.** Today promotes at most one AFC-3
  observation as a review category, with dismiss (per evidence window) and a 14-day snooze
  stored append-only in `maintenance_review`; Progress gains a programme-KPI panel composed
  from target-based attendance, volume patterns, summed adherence and the observation count.
  No notification channel, no composite score and no new metric (`DEC-AFC-05`).

- **AFC-3 first cut: longitudinal observations.** `features/observations.py` reads the existing
  `adherence` and `vbt_performance` payloads and reports at most one repeated pattern per family
  — RIR above/below target, sessions ending with unperformed prescribed slots, VBT cohorts
  outside their calibration band — over the last five comparable sessions in an eight-week
  window (`config/observations.v1.yaml`). Every claim carries the evidence envelope; a family
  that cannot support one abstains with a reason. Produced observations are appended to the new
  append-only `observation` table, idempotent on the evidence id. Exposed at
  `GET /api/observations`, `strength-coach observations` and a Progress panel. No metric is
  recomputed and `workout.summary()` is unchanged.

- **The critique rubric is retired.** Ending a workout no longer scores or persists a critique,
  a history correction no longer rebuilds one, and the rubric engine, eval harness, mark
  ingestion, `critique`/`review`/`calibrate` CLI commands, `/api/calibrate` and
  `POST /api/review/<session>` are removed (`DEC-EVAL-09`). `critique`, `rubric_score` and
  `rubric_mark` rows stay as historical data, readable through the now read-only
  `GET /api/review/<session>`; AFC is the canonical post-workout adherence evaluation. The web
  Review page loses its mark form, calibration button and end-screen "Review workout" entry
  point.

- **AFC-2: one adherence source and a real data-quality block on the completed-workout
  summary.** The summary no longer returns the duplicate `completion` count block; `adherence`
  is the single metric source (`DEC-AFC-01`), and the raw `comparison` on
  `GET /api/workout/<id>` is documented as the display contract for a workout that has not been
  materialised. `quality.flags` is now populated from the adherence and VBT quality payloads
  instead of being a hardcoded empty list, and the payload carries `evidence`: deterministic
  evidence ids (`features/evidence.py`) over the rows each number came from, using the existing
  `insufficient`/`signal`/`evaluation` gate vocabulary. The end screen renders adherence and
  data quality, and readiness-follow-up now reads `adherence.analyse` instead of the coarser
  comparison engine. No schema change.

- **Roadmap consolidation for Athlete Feedback & Coaching (AFC)**: ROADMAP §4.23 is retired and
  its remaining scope moved to the new §4.33. The section never had an approved design, and its
  UI-polish half was already delivered by the P0–P3 UI redesign. AFC-2 is backend and web UI work;
  neither it nor the AFC initiative is Phase 7, which remains the LLM narrative layer. A later
  phase, AFC-2i, renders the same report in the native iOS completion flow. The new canonical plan `docs/plans/AFC.md` records the composition rules, the single evidence
  contract shared with the LLM context builder, the Phase 5A instrument freeze and the separately
  gated AFC-5 adaptation work. `DEC-AFC-01` and `DEC-AFC-02` are added; `DEC-W7-01` stands, so
  planned-session compliance stays out of scope and `LIM-05` is reaffirmed rather than reopened.
  Documentation only: no code, API, schema, threshold or prescription change.

## [1.4.0] — 2026-11-13

### Added

- **Longitudinal VBT performance dashboard**: new read-only `GET /api/performance/vbt` and
  Performance panel report frozen-target cohorts split by exercise, scope/family, rep count
  and target RIR band. It includes weekly mean/median residuals, residual spread/MAD,
  within/above/below-band evidence, actual vs prescribed RIR, deterministic 95% bootstrap
  intervals, the reused 5-observation and 20-observation/8-week gates, per-set drill-down and
  separate within-set per-rep velocity drift with a 5-set/3-consecutive-week descriptive gate.
  Lift and family cohorts are never pooled; there is no cross-exercise score, prediction
  interval, load recommendation or autoregulation. No migration and no iOS change.

- **Completed-workout and historical VBT target analysis**: completed workout, summary and
  History payloads now expose a per-set target comparison built from corrected `clean_set`
  leaf rows and the frozen plan. It reports signed/relative and absolute error, calibration-band
  status, actual RIR vs the target band, target source (final or original plan), override source,
  comparability and explicit exclusion reasons. Per-exercise aggregates report counts,
  mean/median signed delta, mean/median absolute and relative error, within-band and
  above/below-target fractions, actual/prescribed RIR and calibration provenance; no
  cross-exercise composite is produced. Removed items fall back to the original issued target;
  swapped items do not. End-of-workout and History detail sections render the comparison.
  Within-set velocity loss stays separate. No prescription or autoregulation reads the result.

- **VBT target visibility and active-set feedback**: Prescribe shows expandable target
  provenance (band, rep count, RIR band, scope/family, sample size, method, calibration id) and
  an honest reason when no target exists. Active workout cards show the same detail; the logger
  checks the selected exercise, set group, rep count and RIR before treating a target as
  applicable. Velocity-bearing sets receive compact descriptive feedback with target, actual,
  signed/relative delta, calibration-band status and comparability reasons. No prescription,
  load, set termination or autoregulation behavior changes. Additive `vbt` block on the active
  workout API; `vbt.js` is a new client module.

- **Complete VBT target metadata**: issued plan items now carry an optional structured `vbt`
  object (target and band, rep count, RIR band, lift/family scope, sample size, method version,
  calibration id and source) frozen into the workout plan JSON. Calibration rows now persist
  family and MAD metadata, and calibration IDs include scope/RIR/parameter provenance. Exercise
  swaps clear the old lift's target; added exercises have none; set-count changes preserve it.
  Legacy plan snapshots remain visibly legacy and are never reconstructed from today's
  calibration. The fields are additive, including to the iOS plan payload; no migration.

- **Prescription adherence analytics (backend)**: completed workout summaries and history
  detail now expose a versioned `adherence` object comparing actual working sets with the
  original and final in-workout prescription. It reports set completion plus repetition, load
  and RIR attainment, per-exercise/per-set detail, prescription changes and explicit
  attribution/data-quality limitations. It is derived from immutable plan snapshots and the
  current `clean_set` leaf rows; no table or derived metric is persisted, and imported or
  voided sessions return an explicit unavailable result. Existing API fields are unchanged.

- **Workout History adherence breakdown**: History → Session details now renders the adherence
  payload as original and final prescription cards, set completion, rep/load/RIR target
  attainment, expandable per-exercise and per-set target-versus-actual tables, prescription
  changes, unmatched work and data-quality limitations. Unavailable comparisons and imported or
  voided sessions are stated explicitly; status is always text, not colour alone.

- **Longitudinal prescription-adherence analytics**: `GET /api/adherence/analytics` sums
  original and final set completion plus repetition, load and RIR attainment by week or month,
  exercise and session type, with exact numerators/denominators, coverage and per-workout
  drill-down. Progress adds a **Prescription adherence over time** panel with original/final
  trend charts, period and exercise tables, small-sample guards, and links into History session
  details. Imported/voided workouts are excluded; no composite score is computed or stored.

- **Watch device minting and phone-revocation cascade**: the tracked iOS facade config enables
  `watch_enabled`, and a phone's minted watch is revoked in the same transaction when the phone is
  revoked. `DELETE /api/ios/v1/devices/{device_id}` now returns `revoked_watch_ids`, and the CLI
  prints the cascaded watch ids; a watch token can no longer outlive the phone that minted it.
  Existing tokens are otherwise unchanged.

- **Database transfer `--create`**: `tools/db_transfer.py import --create` now allows a missing
  target database. The target is created atomically at the local schema after archive, schema
  and `--force` checks pass; a dry run does not create it, and a newly created target needs no
  backup. Use `--create --upgrade` when importing an older archive.

- **iOS settings panel**: Settings → iOS settings now exposes `mutations_enabled`,
  `issued_plan_ttl_seconds`, `plan_request_ttl_seconds` and `receipt_retention_days` with
  integer/boolean controls, server ranges, descriptions, effective values and the config source.
  Saving validates the complete object and atomically updates `config/ios.v1.yaml`; the server
  re-reads it per request, so no restart is required. Defaults and behavior are unchanged.

- **Database transfer utility**: `tools/db_transfer.py export|import` moves `data/coach.db`
  between machines. The archive carries a manifest with the complete applied migration set and a
  database SHA-256; import fails before touching the target if any migration, checksum or hash
  differs. Default import requires exact schema equality. `--upgrade` accepts an older source
  and applies the missing local migrations, failing on downgrade or divergence.
  `--upgrade-fill` also copies target-only rows into the upgraded copy, requiring the target at
  the local migration version and failing on any source-only row, row conflict, missing primary
  key, or foreign-key/unique/trigger problem. It requires `--force`, refuses a target with WAL
  side files, and writes an automatic `pre-transfer` backup before the atomic replace. No
  authoritative label.

- **Local config in transfers and backups**: `tools/db_transfer.py export --include-local-config`
  now adds the git-ignored local overlays and `config/llm.local.toml` to the archive, with a
  per-file size and SHA-256 in the manifest. Import requires the same flag, verifies every
  file, backs up existing local config, and rolls the database back if the config restore
  fails. `tools/backup_app.py` now includes non-secret local overlays in the full backup while
  always excluding `config/llm.local.toml` and `.env`; `--source-only` omits all local
  overlays. The transfer archive therefore contains the LLM key; handle it as a secret.

### Fixed

- **iOS plan-item identity validation**: the workout-set endpoint now resolves
  `plan_item_index` through the same stable `order_index` identity used by the workout core,
  instead of indexing the current plan list position. A valid identity still resolves after an
  earlier item is removed, while a removed or out-of-range identity returns the intended
  `409 plan_item_mismatch` rather than being misinterpreted or surfacing as a generic 400.

- **Adherence period aggregation**: the longitudinal analytics now keep separate week/month
  accumulators for the original and final prescriptions. A workout whose set count or targets
  were edited no longer double-counts an unmodified plan or blends the two views in period rows;
  each period now reports its own numerators, denominators and target attainment. The overall
  summary and workout drill-down were already separate and are unchanged.

- **Prescription-change provenance**: an item edited in both set count and repetition, load or
  RIR target now reports both `set_count_changed` and `targets_changed`. The set-count branch no
  longer suppresses the target edit, so History and the API show every changed dimension.

### Changed

- **Rubric calibration review (B1) closed.** The review found the remaining disagreement is
  concentrated in two items: rotation (app-assigned labels score neutral while human marks grade
  churn) and essential work (imports without a prescription snapshot are unmeasurable). No weight
  or definition changed; rubric 1.2.0 stays. The outcome and the thin ongoing marking routine are
  recorded in `docs/technical/methodology/RUBRIC-CALIBRATION.md` (`DEC-EVAL-07`), and any retune remains gated to the
  2027-01-22 Phase 5A review.

## [1.3.0] — 2026-11-06

### Added

- **Documentation manifest and archive**: `docs/manifest.yaml` is now the single source of
  truth for public documentation metadata and navigation (id, path, title, description,
  category, status, audience). The Docs API and viewer list and group documents from it, and
  completed plans/closed audits moved to `docs/archive/` behind a new
  `docs/README.md` index. The W0–W12 working reports are grouped in
  `docs/archive/audits/`, the HTTP API reference is split out of `docs/technical/features/WEB-UI.md` into
  `docs/technical/reference/API.md`, and `docs/READINESS.md` gained a reference map. `docs/design/` stays
  maintainer-only (its monitoring design history is indexed from the canonical analysis and
  its final fold waits for the Phase 5A review) and `private/` is never listed or served;
  both rules are enforced by the loader and tests. No application behaviour changed.
- **Body fat is a measurement**: `body_fat_pct` joins the periodic measurement catalogue
  (%, `last`, plausible 3–70; lower-is-better is a display convention, with the U-shaped
  caveat in the note). Migration 0051 copies the historical readiness `Fat_Percent` values
  into the measurement log, and the importer appends future export values idempotently per
  date. Body fat leaves the readiness form, API, CLI and importer (`DEC-MEASURE-02`).
- **Demand-profile evidence ids**: the Exercise details Demand profile form now offers the
  reviewed catalogue's evidence ids as a checklist (citation per id, preselected from the saved
  claim, live count) and sends them with a `supported` rating. A checkbox list replaces the
  native multi-select, which iOS Safari renders as "0 items" regardless of selection.
- **Prescribed-plan browser cache**: the latest deterministic prescription is kept in
  `localStorage` for seven days and restored when Prescribe reloads. The restored notice shows
  the cached date/session beside the current form values, starting requires an explicit
  **Start cached plan** confirmation, corrupt/future timestamps are rejected, and **Discard**
  removes it. A cached plan whose date/session no longer matches the form is discarded instead
  of being shown; changing the form selection invalidates it immediately. Starting the workout
  clears the cache; the server still owns the immutable active-workout plan.
- **Workout per-rep VBT logging**: the Log a set form accepts optional comma/space-separated
  per-rep mean concentric velocities, validates them against the set's reps, derives the set
  mean when omitted, and stores them in the append-only `workout_rep_event` / `clean_rep` path.
- **Accessory-only session type**: the prescription form exposes an explicit `accessory`
  session type. It draws non-essential slots from all four templates, deduplicates by exercise
  and pattern, ranks power last, uses the athlete's session-time target when no minimum target
  is selected, and caps each accessory slot via config (`accessory_max_sets`). The shape
  adds sets toward the target up to that cap, and a final post-modifier cap is applied before
  validation. Accessory review uses an explicit no-main-lift explanation rather than a missing
  template, and the volume budget projects the actual shaped session.

- **Resolver-compatible minimum session**: minimum session now chooses a pre-assignment shape
  instead of deleting a resolver-selected exercise. Essential main/support slots are retained;
  optional patterns are added by least-trained order (84-day recency window) while the target
  allows; accessory sets are kept when time permits. Required patterns are derived from eligible
  candidate pools for retained slots, and an unsupported required pattern is an error. An explicit
  **Accessories only** mode omits main lifts, requires an explicit session type, and reports top
  set as unavailable.
- **History form override**: History → Edit renders the optional per-lift 1–5 post-lift form
  assessment with notes, so imported and live sessions can be rated or corrected through the
  append-only correction path. A blank rating means **leave the existing rating and note
  unchanged**; this sheet does not remove ratings. Form remains rubric-only and never changes
  load, sets or exercise selection.

### Performance

- **Resolver prescription latency**: memoised the rolling schedule per connection/database state,
  cached the immutable settings-registry snapshot and resolver-policy parse, cached E1RM factors
  by effective config/database state, cached VBT calibration by frame content, and cached the
  programme spinal defaults by file stamp. The representative resolver build dropped from
  **133.15 s to 42.13 s on the target ODROID-C4**; see [`docs/technical/architecture/PERFORMANCE-PROFILE.md`](docs/technical/architecture/PERFORMANCE-PROFILE.md).
  Multiprocessing is explicitly not recommended after the sequential result.
- **Per-generation clean-set snapshot**: resolver builds now share one build-scoped
  `clean_sets` snapshot across the four complete evaluator builds. Identical filters are queried
  once; callers receive defensive copies; the snapshot is invalidated by SQLite data version and
  write count and ends with the build. A 2026-11-05 same-DB A/B on the current 375-session
  database measured **46.19 s without the snapshot vs 35.41 s with it** (same seven items); the
  historical 42.13 s figure used 552 sessions and is not directly comparable. The four full
  evaluator builds remain an accepted limitation.

### Changed

- **Conventional deadlift is a primary compound**: `conventional_deadlift` now carries
  `primary_compound: true` in `config/exercises/taxonomy.v1.yaml` (`main_lift` stays false,
  `DEC-RESOLVER-13`). `PRG-RIR-001`'s RIR window therefore covers its logged sets, and the lift
  passes the resolver's top-set classification gate; it is still not in the shipped
  `top_set.eligible_lifts`. The local UI override for it was removed and the generated
  programme/workout documentation was regenerated (digest only).
- **Body fat leaves readiness**: `fat_pct` is no longer accepted by the readiness/workout
  forms, the API, the CLI or the importer. The legacy `readiness_day.fat_pct` column stays for
  provenance and a re-import preserves it; new body-fat entries go through **Measures** or
  `measure --metric body_fat_pct`.
- **Readiness is five fields**: nutrition and hydration are no longer readiness inputs
  (`DEC-READINESS-20`). They are gone from the readiness form, the workout-start panel, the CLI,
  the API validation and the importer; old export columns are ignored rather than rejected.
  Historical `readiness_day` values stay in their legacy columns and a re-import preserves them.
  The constitution's MOD-FAT-001 scale-direction guard is narrowed to the remaining fields
  (1.21.0; no load or threshold change).

### Removed

- **Dead readiness composite**: `readiness_day.composite` / `composite_basis` and the disabled
  `readiness.composite.enabled` config key are removed (migration 0050). No export column fed
  them, no rule or UI read them, and the app computes its own non-authoritative score.

### Fixed

- **Today's progress-snapshot ratio is explained and linked correctly**: the panel linked to
  OUTCOMES.md, which does not define the ratio. It now states the calculation inline (session
  best e1RM vs that lift's prior 84-day best, median across lifts, last 56 days) and links to a
  new **Progress snapshot ratio (Today)** section in WEB-UI.md; OUTCOMES cross-references it as
  a separate index. No calculation change.
- **Measures charts every metric with data**: the page previously showed a single trend chart
  and defaulted to the first metric that had an entry in the loaded page (VO2max), so body fat
  with 828 recorded values had no chart unless the metric filter was changed. The page now
  renders one chart per metric that has recorded values, each fetched through a selectable
  **Chart window** (last 3/6/12 months or all history) and paged at 200 entries per request so
  the window is complete (methods separated, no averaging or interpolation); metrics with no
  data show no chart.
- **Readiness override sits beside the daily score**: the **Override the score** panel moved
  from the Readiness settings page into the Workflow readiness step, below the computed score
  and category table. It names the date it writes (the readiness date above it), covers global
  and per-pattern scopes, and repeats that a category override wins over global and both expire
  with the date. No API or scoring change.
- **Unrated resolver suggestions can reach the preview**: a slot with no automatically
  eligible candidate but unrated suggestions now produces a provisional plan so the athlete
  can see and rate it. The preview marks the plan pending and blocks **Start** until the rating
  is saved and the plan rebuilt; the server also rejects a pending plan at workout start.
- **Native exercise search filter**: typing in an exercise filter now rebuilds the select
  options to the matching subset instead of relying on `option.hidden`, which browsers do not
  reliably honour.
- **Resolver preview load failures**: the Settings resolver preview and Workflow prescription
  build now start short-request background jobs and poll for their results, so a multi-minute
  deterministic build no longer trips the browser's request timeout. Workflow shows elapsed
  seconds while the job runs.
- **Per-rep VBT validation**: rejects rep indices above the set's reps, fractional or
  non-positive indices, duplicate reps, and non-finite or non-positive velocities; valid sparse
  rep measurements remain accepted.
- **CPU job admission**: resolver preview, Workflow prescription and programme forecasts share
  one process-wide CPU slot. Capacity check and registration are atomic; concurrent starts
  cannot exceed the limit and the worker starts after the lock is released.
- **VBT cache isolation**: cached calibration results are deep-copied, so a caller mutating a
  returned result cannot affect subsequent calls.

## [1.2.0] — 2026-11-03

Stable release: beta label removed. The deterministic template resolver ships as an
**opt-in** feature with `resolver.enabled=false` by default. Cardio depth, a reproducible
cardio impulse/shadow load and comparable calibration depth are deferred to v1.3.

### Added

- Deterministic template resolver **acceptance audit closed**: the Workflow top-set control
  now follows `resolver.top_set.mode` instead of the resolver flag, and a read-only lifecycle
  audit closure with completed automated release gates is recorded in
  [`docs/archive/RESOLVER-ACCEPTANCE-AUDIT.md`](docs/archive/RESOLVER-ACCEPTANCE-AUDIT.md); only the manual
  browser Workflow smoke remains.
- Deterministic template resolver **top-set execution integrity**: the Workflow plan now
  renders top-set/back-off groups, prefills the next group's load/RIR/role, keeps plan group
  edits consistent with item sets, clears stale groups on exercise swaps, and validates
  set-group totals/roles before starting or persisting a workout. Resolver snapshots are
  validated before any prescription append.
- Deterministic template resolver **top-set invariant fix**: retired the unsupported
  `resolver.top_set.preserve_total_sets=false` option and made one top set plus back-offs
  always equal the item's working-set total. Historical profile rows with the retired key are
  ignored on load and rejected on explicit write. This removes the silent no-op caused by the
  final top-set resize.
- Deterministic template resolver **Step 6 closure**: final documentation corrected the
  DEC-RESOLVER-01–12 references, 29-key registry/UI count, current implementation status,
  methodology version and forecast/default wording. Acceptance covered the default suite,
  prescription goldens, flag-off equivalence, snapshot validation/legacy fallback,
  critique/top-set/volume exemptions, settings registry/API/UI and preview-to-frozen-workout
  start. The branch is merged; a manual browser smoke remains the only open acceptance item.
- Deterministic template resolver **Step 6 audit remediation**: generated slot snapshots are
  strictly validated (required fields/types/ranges, unique slot ids and exercise assignments,
  assignment completeness); malformed payloads raise instead of silently using the blueprint,
  while NULL/pre-Step-6 payloads without slots remain supported. Duplicate exercise assignments
  are rejected at generation and read boundaries. The critique facts hash now includes accessory
  ranges.
- Deterministic template resolver **Step 6 hardening**: generated prescriptions now persist
  immutable slot specifications alongside the assignment; critique and volume safety exemptions
  read that snapshot, while older or fixed-template rows keep the blueprint fallback. Top-set
  critique roles, fixed forecast option (c), flag-off rollback, policy restore, and a temporary
  real-database copy smoke test are covered. The resolver remains off by default.
- Deterministic template resolver **Step 5 remediation**: shared readiness/date enforcement now
  covers CLI and web resolver previews with explicit `--allow-unknown-readiness`; policy backups
  are written via fsynced temporary files and atomic rename, with active-policy replacement only
  after a successful backup; `resolver.enabled` requires a shared false->true confirmation across
  profile API, CLI and UI; restore uses a deterministic newest-normal-backup selection and a
  non-selectable pre-restore snapshot; and the preview diff covers the full displayed prescription
  rather than assignment/top-set only.
- Deterministic template resolver **Step 5 Settings -> Resolver**: dedicated Settings panel for
  append-only resolver scalars with explicit enable confirmation and guarded-change handling;
  validated structural policy YAML editor with atomic writes, timestamped backups, digest display
  and newest-20 retention; read-only generation preview with chosen/alternative/suggestion-only
  candidates, top-set and projected-week diagnostics, inline suitability rating, regenerate/diff
  and a Start handoff into the existing frozen-workflow path; minimal `resolver validate`, policy
  and preview CLI commands. No volume-target duplication, no automatic fallback and no Step 6 work.
- Deterministic template resolver **Step 4C remediation**: explicit `use_resolver=True` now
  fails when the resolver is disabled or a template is supplied; scheduler availability uses the
  same automatic-candidate classification and slot-aware required-pattern matching as candidate
  pools; the bounded beam tracks required-pattern coverage while expanding partials and retains
  structurally necessary candidates before applying the slot cap; the persisted resolver
  fingerprint is a documented canonical `prescription-input-v3`
  audit hash including effective beam configuration; resolver failures carry a stable
  stage/cause/beam diagnostic, evaluator exceptions are classified separately, required
  patterns are enforced on complete assignments and at final integrity, and public flag-off
  serialization is covered against the fixed path. Fingerprint canonicalisation now distinguishes
  non-finite floats/negative zero and includes DataFrame dtype/index schema.
- Deterministic template resolver **Step 4C pipeline wiring**: `prescribe/resolver.py` runs
  candidate pools, the bounded beam and the read-only evaluator when `resolver.enabled` is on;
  `build_prescription()` dispatches to it and returns the winning feasible prescription built
  once. Selection overrides are rejected, template/drop replacement is treated as infeasible,
  scheduler availability is pool-aware, and generated-session/template/policy/catalogue/input
  provenance is stored through the CLI and workout-start API. Forecast remains fixed option (c)
  until Step 6; Step 5 UI is not started.
- Deterministic template resolver **Step 4B bounded beam**: `prescribe/beam.py` keeps partial
  assignments by deterministic candidate-rank order and runs the real read-only evaluator only on
  the final beam. Defaults are width 4, six candidates per slot and four full evaluations, so the
  default evaluation budget is reachable; no wall-clock cutoff or randomisation. Missing or empty
  eligible pools are field-level failures; malformed or duplicate candidate ids are rejected
  through the evaluator's shared validator; no blueprint fallback. `best` is a feasible result
  only; `diagnostic` preserves the best scored result when none is feasible. Diagnostics count
  partial pruning, candidate-cap removal and final-budget removal, and `exhaustive` is true only
  when none of those limited the search. The generator/pipeline wiring,
  scheduler/volume/selection/critique integration, persistence and forecast work are not started.
- Deterministic template resolver **Step 4A read-only evaluator**: `prescribe/evaluator.py`
  requires exactly one eligible string exercise for every slot, validates it against the slot's
  explicit candidate pool, never substitutes blueprint defaults, and evaluates through the
  existing prescription pipeline once with deterministic post-budget components and no store
  writes. Selection inputs are rejected; drop/template replacement or an omitted exercise is
  reported separately and cannot be a feasible assignment. `EvaluationInputs` is checked against
  the actual build signature, and tests compare the full prescription output across parity cases.
  The bounded beam, generator/pipeline wiring, scheduler/volume/selection/critique integration,
  persistence and forecast work are not started.
- Deterministic template resolver **Step 3 top set/back-off**: the optional main-lift
  top-set structure, preserved total sets, configurable 85% back-offs, DUP/competition RIR
  mapping, taper/deload/fallback rules, top-set protection, top-set-derived warm-ups, the
  opt-in Prescribe ask, role-aware workout logging and clean-set provenance. Migration `0049`
  is additive and straight-set/historical rows remain unchanged. Hinge maximal is now allowed
  for the prescribed hinge main lifts with a warning; accessory/risk hinges remain excluded.
  No joint evaluator, production prescription wiring or Settings -> Resolver panel; the flag
  remains off.
- Deterministic template resolver **historical settings profiles**: loading an append-only
  profile tolerates the retired `resolver.weights.rotation` and `resolver.weights.preference`
  keys and resolves the rest normally without rewriting history; saving an unrelated setting
  strips inherited retired keys, while an explicit new write is rejected. The keys remain absent
  from the registry, defaults, snapshot and UI.
- Deterministic template resolver **Step 2 final audit**: retired the redundant rotation and
  preference score weights (rotation remains the deterministic dwell rule; preference was
  constant for automatic candidates); whole-session provisional spinal scoring now includes
  earlier selections and aggregates duplicate exercise sets before authoritative validation;
  completed-workout dates block same-date prescription fallback even when their mapping is
  empty/malformed; catalogue load/validate/build/digest use one file snapshot; pending-rating
  metadata uses one helper; dwell reasons and injury contributions are preserved; and the
  rotation warning no longer claims rotation 1 for intermediate dwell. No top set, joint
  evaluator, persistence, UI or prescription wiring; the flag remains off.
- Deterministic template resolver **Step 2 remediation**: shared hard eligibility for concrete
  and `pattern:<family>` injury links; safety-checked fixed power slots that fail rather than
  substitute; effective `require_can_do`, `unrated_mode` and `rotation_default`; suggestion-only
  versus automatic selection; required-pattern fallback repair; power/main/secondary availability;
  authoritative provisional spinal-cost deltas; merged workout/prescription history; rotation-1
  no-alternative warning; and separate policy/catalogue digests. No top set, joint evaluator,
  persistence, UI or prescription wiring; the flag remains off.
- Deterministic template resolver **Step 2 generator core**: internal `prescribe/generator.py`
  selects exercises for the four session types from blueprint, policy, settings, history and
  athlete state; `resolver_settings.py` reads the Step 1 scalar settings; the accepted accessory
  pattern-flexibility mapping is in `config/template-resolver.v1.yaml`. It implements rotation,
  eligibility, unrated fallback, required-pattern repair, injury exclusion, provisional coverage
  and the weekly spinal check, plus a pool-aware availability helper. It is not wired into any
  prescription path; the top set and joint evaluator are absent, and the resolver flag is off.
- Deterministic template resolver **Step 1 storage**: structural policy skeleton
  (`config/template-resolver.v1.yaml`), strict loader/validator with digest
  (`prescribe/resolver_policy.py`), 32 profile-backed resolver scalar keys, migration `0048`
  nullable prescription provenance (`template_digest`, `policy_digest`, `input_hash`,
  `generated_session_json`) and `SessionTemplate.digest`. This is storage and validation only;
  the resolver flag is off, no generator is wired and Step 2 is not started.
- Active-workout **per-exercise History** toggle: the last five completed sessions with
  **Show more**, set number, load × reps and RIR. Working sets only, declared history
  equivalents included, current-workout sets excluded and read-only. The plan section is open
  by default so the toggle is visible; `GET /api/exercise-history` serves it.

### Changed

- Resolver Step 1 review corrections: the canonical eligibility key is
  `resolver.eligibility.auto_requires_can_do`; the structural policy loader rejects duplicate
  YAML keys, merge keys and recursive aliases at every level, requires string mapping keys, and
  keeps ordinary anchors/shared aliases valid. It validates the referenced candidate catalogue
  and slot-pool movement patterns, requires every top-set eligible lift to be a taxonomy main
  lift, and normalises missing/permission/invalid-UTF-8 reads with the cause preserved. Resolver
  scalar source metadata now names the effective-dated settings profile rather than the
  structural YAML.
- Removed the unused `athlete_profile.effective_to` column (migration 0046). Profile versions
  are append-only and the current row is the latest by `effective_from`; the end date was never
  written or read, and a new row already amends the previous state (`DEC-STATE-03`).

## [1.1.0-beta.2] — 2026-10-31

Monitoring configuration, relationship CRUD and report-control hardening beta.

### Added

- Read-only **Monitoring & reports** inventory in Settings, with canonical/python-default/
  fixed-code/local-override provenance, a deterministic effective-inventory revision and the
  locked Phase 5A periods.
- Relationship management UI and API over a git-ignored local overlay: source badges, add,
  full-object edit, delete/tombstone, reset and hidden-pair restore. Canonical YAML is unchanged.
- Timestamped exact-byte backups under data/config-backups before every local-overlay write,
  with 20-backup retention and abort-on-backup-failure semantics.
- LIM-27 point 3 report controls: calibration/coverage window previews, volume weeks/date,
  continuity/fatigue as-of dates and retrospective-validation maximum dates.
- Raw symptom history: latest 10 with Show all; strength-test cadence with separate
  measured-test coverage and a link to the existing test-recording form.

### Changed

- Relationship writes require the current revision; stale writes return 409. The UI offers a
  one-click reload-and-retry path without automatically replaying the failed mutation.
- Volume weeks are server-validated to 1–52 and validation maximum dates to 1–100; invalid
  values are rejected rather than clamped.
- The selected coverage window is passed through to coverage notes and counts; active
  calibration remains unchanged by preview requests.

### Notes

- This remains a **beta** release. Phase 5A prospective validation is active through
  **2027-01-22**; no Phase 5A outcome is claimed.
- No monitoring, calibration, prescription, ratio or model behaviour is newly editable.

## [1.1.0-beta.1] — 2026-10-30

Monitoring and longitudinal-performance beta.

### Added

- Raw **Performance** view and read-only monitoring API: formula-derived session-best e1RM,
  rolling median, series breaks, separate degraded observations, session-type/deload/quality
  filters and descriptive dose.
- Configured **relative-strength ratios**, with eligibility-aware history, pair filtering,
  validated in-UI pair configuration and a descriptive-only warning.
- Read-only **monitoring analysis** service: dose and lagged associations, coverage,
  missingness and calibration transparency, exposed through the Performance UI, CLI and
  GET /api/monitoring-analysis.
- Completed-workout descriptive summary and append-only session_feedback.productivity.
- Phase 5A prospective-validation review task on Today (2026-10-30 to 2027-01-22).

### Changed

- Removed the unused athlete-profile fields primary_goal, goal_rank and focus_lifts
  from the database (migration 0044), CLI state import/show, web API and profile form. No rule,
  feature or prescription read them, so behaviour is unchanged. An old state file that still
  sets them is rejected with a clear message instead of silently ignoring the keys
  (DEC-STATE-02).
- Read-only analysis/cache and Performance selector/chart fixes; no prescription, calibration
  or optimisation behaviour changed.

## [1.0.0-beta.2] — 2026-10-29

### Added

- **CI and release gates**: pinned CI dependencies in `requirements.lock`, GitHub Actions
  quality checks on Python 3.11 and 3.12, a source-archive/wheel build, an HTTP smoke test, a
  tag-gated release workflow and protected `main`/release tags.
- **Generated workout-generation example**: a synthetic hinge prescription is rendered from
  the real engine, committed in `docs/technical/methodology/WORKOUT-GENERATION.md` and checked for staleness.
- Documentation drift checks for CLI examples, key configuration defaults, audit regressions
  and troubleshooting guidance.

### Changed

- Release documentation now covers local checks, tag/version rules, recovery and branch
  protection.

## [1.0.0-beta.1] — 2026-10-27

First **v1.0 beta**: the workable app for user testing. The beta label is removed in v1.1.

### Added

- Generated **programme summary** (`tools/programme_summary.py`): the strength-programme review's session, weekly-volume and spinal-exposure tables are rendered from the templates, taxonomy, volume config and `PRG-SPINE-001`. The review now names the sumo deadlift and reports the 5.5/6 bench+hinge week; a stale block fails `tests/test_programme_summary.py`.
- Read-only **weekly volume budget** (`volume --budget`, `GET /api/volume/budget`, Prescribe
  panel): target, safety exemptions, completed sets, projected week, session cap and feasibility,
  plus per-group week status, persistent four-week status and non-essential top-up capacity. It
  writes nothing and changes no prescription (`DEC-VOLUME-06`, step 1 of
  `docs/archive/VOLUME-MODULATION-PLAN.md`).
- Opt-in **per-group volume budget** behind `athlete_profile.volume_budget_enabled` (default
  off): trims or tops up non-essential accessory sets toward each group's effective target,
  cites `MOD-VOL-003` (constitution 1.15.0, amended through 1.17.0), and records
  readiness/deload/spinal cuts in `volume_exemption` so they are never re-added. Main lifts
  keep their template sets; `main_lift_policy` is `preserve` by default. `reduce` is
  implemented as step 2b; `drop` remains step 9c and is recorded but not implemented, so a
  prescription warns if it is selected.
- The weekly dose is explicit: `budget.weekly_total` and per-group `budget.weekly_target` in
  `config/volume.v1.yaml`, validated to match. Change both when changing the total.
- Opt-in **main-lift reduce** (step 2b): with `main_lift_policy: reduce` and the budget enabled,
  a group that was already filled before today has its main-lift items trimmed to
  `budget.main_lift_floor` (default 3 sets). The session type is unchanged, accessory top-up is
  disabled (no cross-group reallocation yet), safety cuts are skipped, and every change cites
  `MOD-VOL-003` (constitution 1.16.0). `drop` remains step 9c.
- Every volume-budget allocation parameter is config-backed: total and per-group targets, the
  **daily/session total cap** (`session_cap.total`) and per-group caps, tolerance/band minimum,
  trim/top-up switches, accessory floor and per-item top-up ceiling, set seconds/warm-up/time
  cap, and the reduce floor. The only profile controls are on/off, policy, and a tightening
  `max_session_minutes`.
- **Cross-group compensation** (steps 9a/9b): `budget.compensation` holds one optional slot
  per session type (dumbbell bench for push, RDL for hinge), inverse-similarity weights and a
  floor. A group filled before today frees its non-essential sets; the report selects the
  best-weighted receiver and shows freed, source, candidates and the selected slot. With
  `apply: true` and the budget profile flag on, the engine adds the selected item with a real
  load and cites `MOD-VOL-004` (constitution 1.17.0). 9b is additive, so it now stops at the
  weekly high tolerance band and does not add when the week is already there. If no load is
  available, it retries with the e1RM basis and then asks for an e1RM in the Prescribe panel
  (CLI prints the `e1rm set` command); it refuses only if still unusable. `drop` remains 9c.
- **Save feedback**: Athlete-page profile saves now show a toast ("Profile saved — new
  version appended"); the other state forms show a generic saved toast on success.
- **Budget UI label fix**: the volume-budget option is now “on”, with a helper explaining
  preserve/reduce/drop and that the main-lift policy is ignored while the budget is off.
- **Volume-ledger coverage plan**: recorded the calendar-window denominator and complete-coverage
  zero-fill design, including break/deload handling and under-MEV eligibility; not implemented.
- **Volume-modulation plan closed**: step 3 is now a standing Today review, not a plan item;
  step 8 effective accounting is live; future model and UI/KPI placeholders remain in the roadmap.
- **Budget effective allocation**: trim/top-up recompute through the 0.25 map when effective;
  session caps/time stay raw. Live remains hard; diff/activation pending.
- **Budget effective counts**: report target selection and effective completed/today/future
  counts; allocation and live activation remain pending. `hard` remains default.
- **Step 8 target audit**: documented the 12-week hard-vs-effective decision audit and stored
  the target-implied effective target table (68.25). Landmarks are not scaled; live accounting
  remains hard and the budget is not migrated.
- **Step 8 map revision**: indirect weights lowered to 0.25 after the target-implied check;
  target-implied total is 68.25 effective sets. Not activated; live accounting remains hard.
- **Step 8 chunk 1**: effective-set ledger infrastructure and the indirect map; `hard`
  remains the default and the live profile is unchanged. Target re-base, budget migration and
  live activation remain chunk 2/3.
- **Roadmap placeholder**: nicer UI, adherence encouragement and KPI/adherence stats;
  future only, no implementation or rule change.
- **Volume-ledger coverage correction**: calendar-window denominator, opt-in complete-coverage
  zero-fill, coverage arithmetic, and an under-MEV clock that resets on break/deload/zero weeks.
  The live profile is set to complete. `unknown` remains the app default.
- **Future personalised volume-response model**: recorded as a shadow-only, gated research
  track (uncertainty, pre-registered prospective run, no prescription change); not implemented.
- **Remaining modules (5c)**: continuity, fatigue-fitness shadow, test cadence and warmup
  are profile-backed and wired; high-intensity exposure is guarded-editable and always on;
  selection is a per-session read-only card. All YAML factors are in the registry; the Modules
  panel carries a behaviour note and docs link.
- **Budget-aware forecast/weekly panels (step 6)**: the programme simulates earlier projected
  sessions in the same ISO week; prescriptions carry a weekly volume panel; Prescribe, Programme
  and Workout show it. `drop` follows the real policy, held only inside the competition window.
- **Modality registry/UI (5b)**: 11 modules with classes, dependencies, citations and
  factor references; every enable delegates to the existing setting; hard-safety entries are
  read-only; `settings modalities`, `/api/modalities` and the Settings Modules panel share the
  same core. Remaining modules are deferred to 5c.
- **Settings UI and guarded settings (step 5)**: profile editor with diff/reset and
  append-only reason; guarded MRV cap and spinal cap/costs with typed `SPINAL` confirmation;
  Drop / volume fill writes a profile budget override; the step-3 volume-review reminder appears
  on Today once the budget is enabled and stays open. Modalities/factors are 5b.
- **Configurable hinge maximal scheme**: `undulation.maximal_hinge_allowed` (default false)
  is profile/config-backed; true lets the maximal scheme use the currently excluded hinge IDs.
  Settings UI exposure follows step 5.
- **Profile-backed feature wiring (7b)**: one resolved `FeatureSettings` per date now drives
  DUP (including the full scheme table), deload, volume landmarks/under-MEV, readiness set
  reduction, e1RM window/source/decay/calibration and plausibility in the engine, forecast, CLI
  and status views. Per-date forecast; no retrospective review; no UI; MRV cap remains guarded.
- **Settings profile (step 4)**: append-only `settings_profile` versions, full resolved
  `prescription_profile` snapshots, precedence profile > config > registry default, guarded-key
  rejection, CLI `settings profile` and GET/POST API, and budget override wiring. No UI; other
  feature loaders are 7b.
- **Settings registry (7a)**: a typed registry and read-through snapshot over DUP, deload,
  MRV/under-MEV, readiness set reduction, e1RM and plausibility, with classes, sources and
  ranges. The deload reactive two-week/two-flare constants moved to `config/deload.v1.yaml`.
  No precedence, profile, UI or behaviour change.
- **Drop confirmation/settings (9c-3)**: a Settings **Drop / volume fill** panel and
  `GET/POST /api/settings/drop`, backed by `config/volume.local.yaml`; per-session competition
  confirmation via `--drop-confirm`/API/Prescribe; candidate-pool validation; computed high band.
- **Drop identity/UX (9c-2)**: derived session labels in Prescribe, Workout, History and the
  programme forecast; an empty technique session can be started and ended as attendance with no
  rubric; `volume_fill` is reviewed against its actual items without a missing-main penalty;
  migration 0038 removes the fixed session-type CHECK.
- **Drop engine (9c-1)**: `budget.drop` candidate pools, high-band technique session, and a
  multi-slot `volume_fill_<original>` below the high band; the filled group's main and
  non-essential work are removed, the original type is recorded, and the rolling schedule maps
  the derived type back to its family. `MOD-VOL-005`/constitution 1.18.0. UI/CLI confirmation,
  labels, history and programme forecast are not part of 9c-1.
- Evidence review for reverse hyperextensions and belt squats: acute biomechanics/EMG only,
  no longitudinal strength or injury outcomes; both remain optional accessories.
- Guided **Workout workflow**: readiness → prescription preview → start → active workout (sets, CSV/per-rep import, end) → post-workout comparison. Readiness settings and Prescribe analysis remain separate pages.
- User-declared **technique throttle** (`MOD-TECH-001`): a one-session 90% load cap and RIR floor of 3, chosen explicitly in the Prescribe UI or with `run --technique-throttle [--throttle-pattern]`. It never reads `form_rating`, stores no state and cannot carry into the next session. The automatic `MOD-FORM-001` variant was rejected; see `docs/technical/methodology/TECHNIQUE-THROTTLE.md`.
- Display-only **e1RM plausibility advisory**: when the e1RM behind a main-lift load is >5%
  above the decayed median of the lift's recent working sets (28 days, ≥3 sets), the
  prescription says so and names both numbers. No load, set or verdict changes; no modifier id;
  not persisted with the prescription (`DEC-E1RM-PLAUS-01`, `ASSUMPTION-37`).
- **e1RM overrides where the lift is on screen**: an **e1RM** action on every Exercises row
  (shows the override in force, appends a new one), and an optional e1RM panel on the
  ended-workout screen — a measured test from the set just performed (which registers a
  high-intensity exposure) or a direct override. Both use the same append-only endpoint as
  the Athlete page and `e1rm set`.
- **Measured-test coverage for P1** (`e1rm tests-needed`, Athlete page): one row per main
  lift with the tests counted, the tests still needed, the gate status and the next action,
  plus a note when a filed test was not counted because the app had no formula estimate inside
  the window before it. Read-only, and built from the same calibration pass, so its counts
  cannot drift from `e1rm calibrate`.
- **Symptom-logging workflow documented** (`docs/technical/readiness/SYMPTOM-LOGGING.md`, linked from the Athlete
  page beside the form): what to write in `settled`, why a settled flare is closed by a new
  level-0 reading rather than an edit, and how the readings drive `MOD-BACK-001`,
  `PRG-EREC-001` and the injury signal.
- **Declared breaks** (`strength-coach break`, Athlete page): an append-only date range for a
  holiday, deload, test week or other break. Every week containing a break day is frozen — it
  leaves the trained-week count, so the DUP cycle and the erector ramp do not advance inside it
  (`DEC-CONTINUITY-04`). A mistake is cancelled by a new row, never an edit; no load, RIR or set
  changes. The scheduled-deload clock is not shifted (`LIM-50`).
- **Minimum-session target shown against the clock** (`LIM-47` mitigated, `DEC-MIN-02`): after a
  workout the ended screen reports target, estimate and measured duration together, and the
  estimate is labelled a planning aid. No load, set or RIR change; calibration stays a later
  option.
- The **technique throttle** is now reachable from the web: `POST /api/prescribe` takes
  `technique_throttle` and `technique_throttle_pattern`, and the Prescribe form has a
  **Technique throttle** tick plus an optional pattern scope. This closes the gap that
  `DEC-TECH-01` had assumed.

### Changed

- **UI/functionality audit closed:** request-body limits, generic 500s, local-date handling,
  atomic workout/import writes, frontend static checks, and the `core.js`/`exercises.js`
  modularisation are merged. The manual browser checklist remains the accepted coverage
  limitation.
- **Ruff backlog cleared:** `ruff check .` is clean and is part of the definition of done. The
  cleanup fixed three undefined names, a duplicate key, a loop-closure binding and dead
  assignments; no runtime behaviour changed.
- **Same-date drop and under-MEV accounting** (`DEC-VOLUME-32`): the revision view now
  also covers `plan_drop` and the under-MEV accessory top-up, so a plan rebuilt on a date
  with a recorded session is counted once in those paths too.
- **Readiness RIR re-solve** (`DEC-READINESS-18`): when readiness raises the RIR target,
  the load is re-solved at the bumped RIR from the factor-scaled e1RM. This changes loads
  for readiness-reduced items; the factor, set reduction and combined-reduction cap keep
  their existing meaning.
- **Quality-limited power work** (`DEC-POWER-02/03`): `box_jump` now carries a stored quality stop rule instead of an RIR target. The item has `effort_model = quality`, a null `rir_target`; migration `0041` persists both; the API, UI, CLI, narrative and proposal show the stop rule; RIR transforms and RIR-compliance analytics skip quality items. Old prescriptions keep their recorded numbers.
- **Same-date plan accounting** (`DEC-VOLUME-30/31`): a plan rebuilt on a date with a recorded session is a revision; the date's recorded sets are excluded from the MRV, spinal and budget baselines and the plan is counted once. A same-date warning and `notes["same_date_session"]` are surfaced; performed-work policy still sees the session.
- **Back-flare alignment** (`DEC-SPINE-07/08`): the bench+hinge sumo is essential; `MOD-BACK-001` holds essential items and high-fatigue spinal lifts at RIR ≥3 with the load re-solved from the same e1RM, and the direct-erector dose is a ceiling that never restores a readiness cut. The sumo is excluded from the maximal scheme; constitution 1.19.0.
- **A level-1 symptom reading is a flare unless a 48-hour settlement is recorded**
  (`DEC-SYMPTOM-04`, Q25 closed). An unrecorded `settled` answer — the CLI and UI default —
  counts as not settled, so `symptom --level 1` no longer clears `MOD-BACK-001` and the
  erector-ramp gate by silence; recording `--settled yes` keeps the non-flare path.
- **Spinal cap raised 3 → 6**, the low-bar competition squat now counts as one high-fatigue
  exposure, and the bench+hinge support becomes a low-rep **sumo deadlift** (3×3–5, e1RM-derived) at 2.5. Standard weeks
  are 4 (bench+squat) or 5.5 (bench+hinge), leaving limited headroom; constitution 1.14.0
  (`DEC-SPINE-05`, Q24 closed).

- The e1RM behind a main-lift load is now an explicit **selector** rather than an implicit
  best-of-window: `median` (28-day robust window, the default), `best_usable` or `most_recent`
  (`DEC-E1RM-SOURCE-01`). Median can prescribe materially below a single great day, by design.
- The weekly spinal cap gains a one-directional trim: a non-essential erector slot is dropped
  when that alone brings the week to the cap, and the veto stands (naming the exposures) when
  essential work is the cause (`MOD-SPINE-001`, `DEC-SPINE-03`). The cap was 3 at that point; it was later raised to 6 by `DEC-SPINE-05`.
- Volume `under`/`high`/`over` status is judged per **landmark group**; the ledger exposes
  `group` and `group_average` per row (`DEC-VOLUME-05`).
- The weekly spinal cap's **squat classification** was documented with the evidence that ranks
  the variants: the low-bar competition squat has the most forward lean and erector demand, the
  safety-squat bar the most upright trunk. It was later resolved by `DEC-SPINE-05`: the cap is
  raised 3 → 6 and the competition squat counts at cost 1.
- **Two implemented modifiers are now declared in the constitution**: `MOD-TECH-001` and
  `MOD-MIN-001` were cited by the engine and the UI but absent from the document. Both are
  explicit one-session user requests, never automatic (constitution 1.13.1). The
  closed-question register and the roadmap's completed next-actions/gaps were also pruned to
  live items.
- **bench+squat no longer repeats the squat session's main lift.** Its 4-set squat support is
  the **competition squat** — a different bar, and the squat with real recent data — instead of
  a second SSB exposure two days later. Set count and squat-pattern volume are unchanged
  (`DEC-PROGRAMME-08`).

### Fixed

- `e1rm_source` was read by nothing: changing it to `median` changed no prescription. Unknown
  values now raise at config load instead of silently defaulting.
- `MOD-FAT-001`'s first-set RIR-drop branch was documented but never implemented. Removed, with
  the noise-floor reasoning recorded in `OPEN-QUESTIONS` Q23 (`DEC-RIR-04`, constitution 1.13.0).
- `MOD-VOL-002` added an under-MEV set to the wrong sub-pattern every session (a low
  `core_flexion` grew `ab_wheel`; a low `squat_unilateral` grew `split_squat`) and re-fired
  indefinitely. It now acts on the group that is actually under.
- The retired A/B/C labels still appeared in `PRG-RIR-001`'s rule scope and in `day_roles`
  in the exercise taxonomy. Both now list the four canonical session types
  (`DEC-SESSION-01`), and tests pin the vocabulary so the labels cannot return.
- A gap reduction could raise `UnboundLocalError` when a bodyweight item was the first one in
  the loop (box jump): its branch read `applied`, which only the load branch bound. Both
  branches now share the readiness+continuity budget, so a bodyweight set drop records the
  factor it actually used (`DEC-W3-02`).

- A readiness override did nothing on a day without a numeric score: `compute()` returned
  empty category scores and the engine only ran when the status was `ready`, so the override
  was stored, displayed and ignored. It now supplies the factor for the categories it covers
  (the status still says `insufficient`/`unknown` and the injury ceiling still caps it). A
  misspelt `category:<name>` scope is rejected instead of stored and silently ignored
  (`DEC-READINESS-17`, `READINESS-SCORE` §2.2a).

### Planned

- v1.1 cardio depth: capture audit, reproducible impulse, shadow 7/28-day load context, and a
  later model decision only after enough data (ROADMAP §4.13a). No automatic load effect.
- Comparable calibration depth: live-workout snapshots and per-rep data, per-item comparable
  counts, and a pre-declared rubric review (ROADMAP §4.14).

## [0.4.0] — 2026-10-25

**Audit, documentation and form closeout.** This release packages the post-v0.3 audits, UI
documentation contract, form assessment and calibration milestone. Cardio depth and comparable
 calibration implementation move to v1.1.

### Changed

- Exposed cumulative load reductions below 0.80 and added a stacked decay/readiness/deload test;
  no total-stack cap or load change.

- Exposed cumulative load reductions below 0.80 and added a stacked decay/readiness/deload test;
  no total-stack cap or load change.
- Closed Q7: floor-only RIR veto accepted; easier sets remain reported, not violations.
- Closed Q2/Q8: weighted one-exercise-per-session spinal exposure accepted; stale distinct-type wording corrected.
- Closed Q1: date-only imported sessions accepted; no timestamp backfill or inferred duration.
- Closed Q21: the current A/B/C exercise-comparability guard is accepted as-is.
- Closed Q6: current readiness merge and non-authoritative composite architecture accepted;
  Q3 documented as a manual anchor plus symptom input.
- PRG-SCHED-001 wording/scope now uses canonical session types (`squat`, `bench_squat`),
  not legacy Day A/C labels. No behaviour change.
- Retired derived `clean_set.form_score` after the per-exercise backfill; source Form remains in
  `raw_row.payload`. New `session_form_rating` is authoritative.

### Added

- Weakness-targeting test plan (`docs/plans/WEAKNESS-TARGETING-PLAN.md`, ROADMAP §4.20.3): own-lift
  noise-aware definition, retrospective screen, opt-in N-of-1/alternating blocks, decision
  gates. Plan only; no targeting.
- Evidence review for parent-variant e1RM ratios: they are relative performance profiles, not
  weakness or injury measures. Display-only prior at most; no targeting (`DEC-SELECT-09`).
- UI documentation P0–P4: deep-linkable docs (`#docs?doc=...&anchor=...`), stable heading IDs,
  a canonical `docs/technical/reference/UI-MAP.md`, help + link on every panel, a Related footer on every UI-linked
  document, and `tools/check_ui_docs.py` coverage/link checks.
- Descriptive form trend in Outcomes and prior-form context in Review; no prescription use.
- Backfilled historical imported Form ratings per exercise (average of valid sets, inverted
  1=best → 5=worst, rounded half-up) into the new session form table.
- Optional post-lift form assessment, one 1–5 rating per exercise, editable in Workout and
  History; rubric 1.2.0 adds `FORM_ASSESSMENT` at weight 0.05.
- Dark mode with System / Light / Dark selection on the Settings page; stored per browser.
- History page with paginated sessions and append-only correction of completed/imported
  sessions; edits supersede old sets, rebuild totals/critique and mark re-review.
- Whole-session void/unvoid (audited, excluded from metrics/calibration) and set/rep VBT overrides.
- Evidence review for top set + back-off sets: specific overview plus indirect high-load/
  multiset/autoregulation evidence; no direct trial against the current programme; no change
  recommended yet.
- Optional per-rep velocity CSV in Workout mode, joined to set-level rows by exercise + set;
  append-only rep detail, per-set first/last/loss display, a descriptive `/api/rep-velocity`
  session report and a stratified `/api/rep-velocity/analysis` report. Missing table leaves the
  existing import unchanged. Evidence review: descriptive only, no RIR or injury prediction.
- Explicit `spinal_cost` for every high-fatigue entity; `single_leg_db_rdl` documented as
  non-counting; at-cap/headroom display in prescriptions. Cap unchanged.

### Fixed

- History corrections are now atomic: forms are validated before any write, set/form/feedback/audit
  mutations share one transaction, and a failed critique rebuild uses a savepoint instead of
  committing partial history. Rollback tests cover invalid forms and injected failures.
- Dynamic form-follow-up docs links used bare filenames; both now use `docs/...`, and the P4 checker scans JavaScript-generated docs links and requires their `Related` footer.
- Added a partial index on `clean_set(supersedes_id)`; the append-only leaf lookup was
  O(n²) and made Today, Review, rubric calibration and Athlete-state requests slow after
  history growth.
- Readiness saves now accept the optional `wearable_score` (migration 0029) and are
  all-or-nothing, so a rejected field cannot leave a partial readiness day.
- Workout materialisation now classifies added bodyweight load through the domain resolver and
  derives session main lifts from actual sets; incomplete workouts carry a flag. Single-set
  e1RM sources emit a confidence warning.

### Added

- Read-only regime-change check: `regime` CLI, `/api/regime` and Prescribe panel for a main
  lift collapsing while a same-category substitute rises.
- Web **Settings** tab: enable/disable and configure the local LLM (write-only key), browser-only
  Prescribe defaults, and read-only app paths. New `/api/settings` endpoints.
- Rubric 1.1.0 scores measured live-workout duration; imported sessions remain
  unmeasurable. Prescription items expose `e1rm_source_sets` (migration 0027).

### Changed

- Save/review/workout actions now show a non-blocking toast confirmation; End review
  also disables the button while saving.
- Programme copy no longer mentions legacy A/B/C; the exercise catalogue table now fits its
  panel with fixed columns and a responsive narrow layout.
- Minimum-session target and deeper-tier controls are hidden until the mode is ticked, with
  an explanatory note; load/RIR behaviour unchanged.
- Evidence labels in the UI: e1RM estimate, readiness heuristic, configurable volume
  landmarks, ordinal spinal cap, weak deload evidence and heuristic minimum session.

### Added

- W5 read-only prospective review: `prospective` CLI, `/api/prospective` and Outcomes panel
  with stable-lift status, attendance, work completion, RIR, duration and flags.

### Documented

- Corrected the `metric_definition` claim: it supports measurements, not a live
  readiness composite; dynamic readiness metrics still need code/config work.
- Engine audit W0–W12 closed; implemented fixes, deferred policy choices and 36 open
  limitations consolidated.
- W11/W12 closeout: one test-count source, duration wording, public-data inventory and
  exact sample counts generalised.
- W10 age-in-state audit: optional `birth_year` proposal, age-conditional wording and no
  age-based load rule.
- W8 volume-balance audit: current 57-set split, spinal/time accounting and four
  options; no change.
- W5 prospective evaluation protocol: stable-lift e1RM, attendance, planned-vs-completed,
  RIR, duration, symptoms and sRPE definitions; no model or policy change.
- W4 programme-evidence audit: rule classes, confidence, qualified claims and no new model.
- Limitations register indexing all open, mitigated and accepted audit limitations.
- W2 load-lineage audit: bodyweight added-load misclassification, incomplete-workout
  provenance and e1RM coverage gaps.
- W9 spinal-cap audit: zero-headroom normal week, exact-cap trigger behaviour, missing
  high-fatigue costs and cap/headroom options.
- W1/W7 attendance audit and implementation: schedule simulations, shared attendance summary,
  Today/Outcomes display, forecast-deload fix and session-time cap.
- W0 execution-path map: complete flow, modifier ownership/order, input risks, test
  coverage and candidate findings.
- W3 modifier-interaction audit: six deload-order, set-floor, load-stack and RIR defects
  fixed with regression tests.
- Canonical `METHODOLOGY.md`, `PRIVACY.md`, generalised public examples and the public/private
  boundary; architecture/LLM contract reconciled with the actual bounded set-count proposal.
- Focused spinal-load review: keep the ordinal cap; no load/RIR/set weighting.
- Heavy spinal advisory: RIR ≤ 1 sets on high-fatigue spinal exercises shown as context only.

### Changed

- Replaced the legacy A/B/C session fields and overrides with four canonical session types
  (`squat`, `hinge`, `bench_squat`, `bench_hinge`). Migration 0023 reparses imported sessions
  from their preserved raw exercise composition, leaves unresolved sessions `unknown`, and
  drops `session_day`/`day_guess`. `--day` and `--start-day` are removed; use
  `--session-type`.

### Added

- Attendance summary shared by Today and Outcomes: completed/target, shortfall, family and
  session-type exposures, measured duration and symptom coverage; no prescription effect.
- `max_session_minutes` now tightens the planned cap and warns; it does not cut sets.
- Minimum effective session (`MOD-MIN-001`): an explicit, volume-only 30/45/60-minute fallback
  that preserves main lifts by default and offers a separate deeper tier. No load/RIR change;
  provenance and UI/CLI controls included.
- UI start-workout now commits the plan as a stored prescription with item and modifier
  provenance in one transaction; the UI prescribe preview remains read-only.
- Readiness feedback: a read-only follow-up of `MOD-FAT-001` reductions from completed workout
  snapshots and CLI modifiers, including planned-versus-actual sets, sRPE, RIR, e1RM and
  7-day symptoms; no tuning.
- Quick readiness presets and display-only context flags, with ordinary `preset` entries and
  an explicit empty-by-default HRV/RHR suppression config.
- High-intensity exposure tracking: tests auto-register a non-volume exposure, near-max
  attempts/competition/unplanned work can be logged, and a conservative recovery guard warns or
  blocks another maximal exposure without changing loads. See `docs/plans/HIGH-INTENSITY-EXPOSURE-PLAN.md`.
- Workout mode foundation: start a workout from a prescription, required pre-workout readiness,
  manual set entry, removable sets, timer, editable measured duration, session RPE, end and
  abandon.
- Workout session/API/UI; a prescription snapshot is frozen at start so later regeneration
  cannot rewrite what was shown.
- Completion materialises workout sets into `session`/`clean_set`, shows actual vs modified
  plan and original prescription, persists the deterministic rubric, and closes the workout
  when review marks are saved.
- In-workout plan overrides: adjust planned sets, swap/add/remove exercises, append-only events.
- In-workout CSV import (paste or file): `Exercise,Set,RPE,Value,Weight,Reps`; RPE→RIR mapping,
  preview/conflicts/apply/undo, replace matching sets, and add recognised new exercises to the plan.
- Inline actual-set edit, review-page planned-vs-actual summary, exercise details popup, and
  partial workout CLI (status/add/update/remove/end/import).

## [0.3.0] — 2026-10-20

### Added

- Retrospective walk-forward validation report
  (`strength-coach validate`, API and Prescribe panel). It is explicitly retrospective, not
  prospective.
- Display-only own-history e1RM context on exercise-selection candidates. It never affects the
  score, ranking, comparability class or prescription.
- Selection A/B/C comparability guard; A applies, B requires confirmation, C is never automatic.
- Readiness volume valve, weekly volume ledger, MRV cap, under-MEV accessory progression.
- Scheduled deload suggestion + automatic reactive deload.
- 50/70/85 warm-up ramp and 10-week 3RM/5RM cadence.
- Readiness score, per-lift readiness, HRV/RHR baselines and e1RM calibration/decay.
- Descriptive progress dashboard and local web coverage for these surfaces.

### Changed / decided

- Strength fatigue model remains **shadow-only**; it lost the retrospective persistence baseline.
- Calibrated continuity remains **rejected**; fixed 14/28/56 bands stay in use.
- No weakness/injury-targeted selection. Injury remains exclusion/penalty/ceiling.
- Strength-programme review closed; future items moved to ROADMAP §4.20.
- Session duration remains manual/optional; no automatic timestamp feature.

### Validation

- 604 tests pass locally, including 15 private integration tests (589 public).
